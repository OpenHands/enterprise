"""Tests for the dev IDP module — an email+password login that plugs into
the OAuth v2 flow as a real ``oauth_providers`` row (OHE-3381).

These tests exercise:

* ``derive_idp_user_id`` — deterministic, case-insensitive UUID derivation
* ``is_idp_available`` / ``_get_integrated_idp_provider`` — gating logic
  (whether the integrated IDP's ``oauth_providers`` row exists; independent
  of whether a real IDP is also configured)
* ``GET /oauth/idp-login`` — redirects to whichever IDP ``get_first_idp``
  (most-recently-created) resolves to
* ``GET /oauth/{provider_id}/login`` — for the integrated IDP's row,
  redirects to the dedicated email+password pages instead of starting an
  OAuth flow
* ``GET /oauth/idp/login`` / ``GET /oauth/idp/signup`` — serve the
  HTML forms
* ``POST /oauth/idp/signup`` — creates an account, hashes the password,
  completes the login
* ``POST /oauth/idp/login`` — verifies the password, completes the login
* Error cases — 404 when unavailable, invalid credentials, taken email,
  password validation
"""

from __future__ import annotations

import uuid
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import ANY, AsyncMock, MagicMock, call, patch
from urllib.parse import parse_qs, urlparse

import jwt as pyjwt
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from openhands.app_server.services.jwt_service import JwtAudience, JwtService
from openhands.app_server.utils.encryption_key import EncryptionKey
from server.auth.password_hashing import hash_password, verify_password
from server.constants import SIGNUP_LINK_EXPIRY_HOURS
from server.licensing.limits import UserLimitReachedError
from server.routes import idp
from server.routes.idp import (
    IDP_INVITE_PATH,
    IDP_LOGIN_PATH,
    IDP_SIGNUP_PATH,
    derive_idp_user_id,
    is_idp_available,
)
from server.routes.org_invitation_models import InvitationInvalidError
from storage.auth_provider_details import PasswordProviderDetails
from storage.default_org_service import MembershipOutcome
from storage.instance_settings import InstanceSettings

# Fixed id used in route-dispatch tests (``/oauth/{id}/login`` etc.) that
# exercise the integrated IDP through ``oauth_v2.py``'s generic
# provider-id-keyed routes. Not a sentinel the app recognizes specially —
# just a stand-in DB id that ``_available()`` wires ``AuthProviderStore``
# lookups to resolve to the fake integrated-idp row below.
_TEST_IDP_PROVIDER_ID = 999001


def _fake_integrated_idp_provider(
    provider_id: int = _TEST_IDP_PROVIDER_ID,
    details: PasswordProviderDetails | None = None,
):
    """A ``MagicMock`` standing in for the integrated IDP's real DB row."""
    provider = MagicMock()
    provider.id = provider_id
    provider.kind = PasswordProviderDetails.__name__
    provider.is_idp = True
    provider.enabled = True
    provider.details = details or PasswordProviderDetails()
    provider.title = 'Password Login'
    return provider


# ── fixtures ──────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def link_store():
    """Stand-in ``auth_provider_users`` store with no pre-existing link.

    Tests asserting link behavior configure ``link_store.get`` themselves.
    """
    with (
        patch(
            'server.routes.idp.AuthProviderUserStore.get',
            new_callable=AsyncMock,
            return_value=None,
        ) as get,
        patch(
            'server.routes.idp.AuthProviderUserStore.link',
            new_callable=AsyncMock,
        ) as link,
    ):
        yield MagicMock(get=get, link=link)


@pytest.fixture
def app():
    """FastAPI app with idp_router and oauth_v2_router."""
    from server.routes import oauth_v2

    application = FastAPI()
    # Register idp first (as in saas_server.py) so its literal routes
    # match before the parameterized oauth_v2 routes.
    application.include_router(idp.idp_router)
    application.include_router(idp.idp_status_router)
    application.include_router(idp.idp_password_router)
    application.include_router(idp.idp_invite_router)
    application.include_router(oauth_v2.oauth_v2_router)
    return application


@contextmanager
def _authenticated_as(app, user_id: str | None):
    """Override ``get_user_id`` so the authenticated password endpoints see
    ``user_id`` as the current user (``None`` simulates no active session)."""
    from openhands.app_server.user_auth import get_user_id

    app.dependency_overrides[get_user_id] = lambda: user_id
    try:
        yield
    finally:
        app.dependency_overrides.pop(get_user_id, None)


@pytest.fixture
def client(app):
    return TestClient(app)


def _mock_user(
    *,
    user_id: str | None = None,
    email: str = 'dev@example.com',
    accepted_tos=None,
    password_hash: str | None = None,
):
    """Create a mock User object."""
    import uuid

    user = MagicMock()
    user.id = uuid.UUID(user_id) if user_id else uuid.uuid4()
    user.email = email
    user.accepted_tos = accepted_tos
    user.user_consents_to_analytics = False
    user.is_disabled = False
    user.deletion_pending = False
    user.password_hash = password_hash
    return user


@contextmanager
def _available(
    has_password_super_admin: bool = True,
    provider_id: int = _TEST_IDP_PROVIDER_ID,
    details: PasswordProviderDetails | None = None,
    deployment_mode: str = 'self_hosted',
):
    """Make the integrated IDP available (its ``oauth_providers`` row exists).

    Patches ``_get_integrated_idp_provider`` (the single source of truth for
    availability and the row's id, used by both ``idp.py`` and, through
    ``is_idp_available``, the web-client config) *and*
    ``AuthProviderStore.get_by_id`` (used by ``oauth_v2.py``'s generic
    ``/oauth/{id}/...`` routes) so both halves of the integrated-IDP
    dispatch agree on the same fake row.

    ``has_password_super_admin`` simulates whether a super admin who can log
    in with a password already exists (default ``True``, the common case —
    login works normally, sign-up is unreachable) or not (``False`` —
    sign-up is the only reachable form, login redirects to it). The latter
    covers both "no super admin row at all" and "a super admin row exists
    but ``password_hash`` is still ``NULL``" — ``UserStore
    .has_super_admin_with_password()`` (patched here) treats both the same
    way. See the module docstring on ``server.routes.idp`` for the full
    state machine.
    """
    fake_provider = _fake_integrated_idp_provider(provider_id, details)
    with ExitStack() as stack:
        stack.enter_context(
            patch(
                'server.routes.idp._get_integrated_idp_provider',
                new_callable=AsyncMock,
                return_value=fake_provider,
            )
        )
        stack.enter_context(
            patch(
                'storage.auth_provider_store.AuthProviderStore.get_by_id',
                new_callable=AsyncMock,
                return_value=fake_provider,
            )
        )
        stack.enter_context(
            patch(
                'server.routes.idp.UserStore.has_super_admin_with_password',
                new_callable=AsyncMock,
                return_value=has_password_super_admin,
            )
        )
        stack.enter_context(patch('server.routes.idp.DEPLOYMENT_MODE', deployment_mode))
        yield fake_provider


@contextmanager
def _unavailable():
    """Make the integrated IDP unavailable (no ``oauth_providers`` row)."""
    with patch(
        'server.routes.idp._get_integrated_idp_provider',
        new_callable=AsyncMock,
        return_value=None,
    ):
        yield


def _patch_complete_login():
    return patch(
        'server.routes.idp._complete_idp_login',
        new_callable=AsyncMock,
    )


def _patch_audit_log():
    """Replace the recorder the IDP routes write audit events with."""
    return patch('server.routes.idp.record_audit_event', new_callable=AsyncMock)


def _recorded_actions(mock_record) -> list[str]:
    return [recorded.kwargs['action'] for recorded in mock_record.await_args_list]


def _post_invite(client, token: str, password: str = 'password123'):
    return client.post(
        f'/oauth/{IDP_INVITE_PATH}',
        data={'token': token, 'password': password, 'confirm_password': password},
        follow_redirects=False,
    )


def _in_one_day() -> datetime:
    """An invitation expiry (naive UTC, like ``OrgInvitation.expires_at``)."""
    return datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=1)


def _make_jwt_service() -> JwtService:
    key = EncryptionKey(kid='test', key=SecretStr('test-secret-key'), active=True)
    return JwtService(keys=[key])


def _patch_jwt_service(jwt_svc: JwtService):
    """Patch the shared JWT service used by ``_create_signup_link_token`` /
    ``_verify_signup_link_token`` (both locally import
    ``storage.encrypt_utils.get_jwt_service``, same as ``oauth_v2_refresh``)."""
    return patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc)


def _signup_token(
    email: str,
    org_id: uuid.UUID | None = None,
    role: str = 'member',
    invitation_token: str | None = None,
    *,
    credential_state: str | None = None,
    expires_in: timedelta = timedelta(hours=SIGNUP_LINK_EXPIRY_HOURS),
) -> str:
    """A sign-up link token for the JWT service patched by ``_patch_jwt_service``.

    Without ``credential_state`` the token has no ``sv`` claim, like a link
    minted before replay protection: it is never reported as already used.
    """
    if credential_state is not None:
        return idp._create_signup_link_token(
            email,
            org_id=org_id,
            role=role,
            invitation_token=invitation_token,
            credential_state=credential_state,
            expires_in=expires_in,
        )
    from storage.encrypt_utils import get_jwt_service

    payload = {
        'purpose': idp._SIGNUP_LINK_PURPOSE,
        'email': email.strip().lower(),
        'role': role,
    }
    if org_id is not None:
        payload['org_id'] = str(org_id)
    if invitation_token is not None:
        payload['invitation_token'] = invitation_token
    return get_jwt_service().create_jws_token(
        payload, expires_in=expires_in, audience=JwtAudience.SIGNUP_LINK
    )


@pytest.fixture
def jwt_svc():
    return _make_jwt_service()


@contextmanager
def _superadmin():
    """Make the caller pass ``require_permission`` / ``authorize_permission``
    checks for any superadmin-only permission -- same technique as
    ``test_super_admins.py``: short-circuit the org-role lookup to ``None``
    and stack a ``superadmin`` super role on top."""
    superadmin = MagicMock()
    superadmin.name = 'admin'
    with (
        patch(
            'server.auth.authorization.get_user_org_role',
            AsyncMock(return_value=None),
        ),
        patch(
            'server.auth.authorization.get_user_super_role',
            AsyncMock(return_value=superadmin),
        ),
    ):
        yield


# ── derive_idp_user_id ────────────────────────────────────────────────


class TestDeriveIdpUserId:
    def test_deterministic(self):
        """Same email always produces the same user id."""
        uid1 = derive_idp_user_id('dev@example.com')
        uid2 = derive_idp_user_id('dev@example.com')
        assert uid1 == uid2

    def test_case_insensitive(self):
        """Email case does not change the derived id."""
        uid1 = derive_idp_user_id('Dev@Example.COM')
        uid2 = derive_idp_user_id('dev@example.com')
        assert uid1 == uid2

    def test_whitespace_stripped(self):
        """Leading/trailing whitespace does not change the derived id."""
        uid1 = derive_idp_user_id('  dev@example.com  ')
        uid2 = derive_idp_user_id('dev@example.com')
        assert uid1 == uid2

    def test_different_emails_different_ids(self):
        """Different emails produce different ids."""
        uid1 = derive_idp_user_id('alice@example.com')
        uid2 = derive_idp_user_id('bob@example.com')
        assert uid1 != uid2

    def test_returns_valid_uuid_string(self):
        """The derived id is a valid UUID string."""
        import uuid

        uid = derive_idp_user_id('dev@example.com')
        parsed = uuid.UUID(uid)
        assert parsed.version == 5


# ── is_idp_available / _get_integrated_idp_provider ─────────────────────


class TestIsIdpAvailable:
    def test_disabled_when_no_row(self):
        with patch(
            'server.routes.idp.AuthProviderStore.get_first_by_kind',
            new_callable=AsyncMock,
            return_value=None,
        ):
            import asyncio

            result = asyncio.run(is_idp_available())
        assert result is False

    def test_enabled_when_row_exists(self):
        with patch(
            'server.routes.idp.AuthProviderStore.get_first_by_kind',
            new_callable=AsyncMock,
            return_value=_fake_integrated_idp_provider(),
        ):
            import asyncio

            result = asyncio.run(is_idp_available())
        assert result is True

    def test_disabled_when_row_is_disabled(self):
        """An admin can switch the integrated IDP off; that must hide it from
        the login screen and 404 its routes, exactly like a missing row."""
        provider = _fake_integrated_idp_provider()
        provider.enabled = False
        with patch(
            'server.routes.idp.AuthProviderStore.get_first_by_kind',
            new_callable=AsyncMock,
            return_value=provider,
        ):
            import asyncio

            result = asyncio.run(is_idp_available())
        assert result is False

    def test_queries_integrated_idp_category(self):
        """``is_idp_available`` looks up the row by
        ``PasswordProviderDetails.__name__`` specifically -- not just "any
        IDP"."""
        with patch(
            'server.routes.idp.AuthProviderStore.get_first_by_kind',
            new_callable=AsyncMock,
            return_value=None,
        ) as mock_get:
            import asyncio

            asyncio.run(is_idp_available())
        mock_get.assert_awaited_once_with(PasswordProviderDetails.__name__)

    def test_enabled_even_when_real_idp_configured(self):
        """Availability is governed solely by whether the integrated IDP's
        own row exists -- a configured real IDP does not affect it (and,
        per ``get_first_idp``'s most-recent-first priority, does not
        necessarily take priority over it for ``/oauth/idp-login`` either;
        see ``storage.oauth_provider_store``)."""
        with (
            patch(
                'server.routes.idp._get_integrated_idp_provider',
                new=AsyncMock(return_value=_fake_integrated_idp_provider()),
            ),
            patch(
                'storage.auth_provider_store.AuthProviderStore._has_real_idp',
                new_callable=AsyncMock,
                return_value=True,
            ),
        ):
            import asyncio

            result = asyncio.run(is_idp_available())
        assert result is True


# ── _get_integrated_idp_provider ─────────────────────────────────────────


class TestGetIntegratedIdpProvider:
    def test_returns_row_when_available(self):
        fake = _fake_integrated_idp_provider()
        with patch(
            'server.routes.idp.AuthProviderStore.get_first_by_kind',
            new_callable=AsyncMock,
            return_value=fake,
        ):
            import asyncio

            result = asyncio.run(idp._get_integrated_idp_provider())
        assert result is fake

    def test_returns_none_without_row(self):
        with patch(
            'server.routes.idp.AuthProviderStore.get_first_by_kind',
            new_callable=AsyncMock,
            return_value=None,
        ):
            import asyncio

            result = asyncio.run(idp._get_integrated_idp_provider())
        assert result is None

    def test_returns_row_even_when_real_idp_configured(self):
        with (
            patch(
                'server.routes.idp.AuthProviderStore.get_first_by_kind',
                new_callable=AsyncMock,
                return_value=_fake_integrated_idp_provider(),
            ),
            patch(
                'storage.auth_provider_store.AuthProviderStore._has_real_idp',
                new_callable=AsyncMock,
                return_value=True,
            ),
        ):
            import asyncio

            result = asyncio.run(idp._get_integrated_idp_provider())
        assert result is not None


# ── GET /oauth/idp-login redirect ─────────────────────────────────────────


class TestIdpLoginRedirect:
    def test_redirects_to_idp_provider(self, client):
        """``/oauth/idp-login`` redirects to ``/oauth/{id}/login`` for
        whichever provider ``get_first_idp`` resolves to -- here, the
        integrated IDP's row."""
        fake = _fake_integrated_idp_provider()
        with patch(
            'storage.auth_provider_store.AuthProviderStore.get_first_idp',
            new_callable=AsyncMock,
            return_value=fake,
        ):
            response = client.get('/oauth/idp-login', follow_redirects=False)
        assert response.status_code == 302
        assert f'/oauth/{fake.id}/login' in response.headers['location']

    def test_returns_404_when_no_idp_configured(self, client):
        with patch(
            'storage.auth_provider_store.AuthProviderStore.get_first_idp',
            new_callable=AsyncMock,
            return_value=None,
        ):
            response = client.get('/oauth/idp-login', follow_redirects=False)
        assert response.status_code == 404


# ── GET /oauth/{id}/login redirects to the dedicated pages for the ──────
# ── integrated IDP's row ─────────────────────────────────────────────────


class TestOAuthV2LoginRedirectsIdp:
    def test_redirects_to_idp_login_page(self, client):
        with _available():
            response = client.get(
                f'/oauth/{_TEST_IDP_PROVIDER_ID}/login', follow_redirects=False
            )
        assert response.status_code == 302
        assert f'/oauth/{IDP_LOGIN_PATH}' in response.headers['location']

    def test_forwards_redirect_url(self, client):
        with _available():
            response = client.get(
                f'/oauth/{_TEST_IDP_PROVIDER_ID}/login',
                params={'redirect_url': '/dashboard'},
                follow_redirects=False,
            )
        location = response.headers['location']
        assert 'redirect_url=%2Fdashboard' in location

    def test_404_when_no_such_provider(self, client):
        """Not an "integrated IDP disabled" case anymore -- just the
        standard ``_get_provider`` 404 for an id with no row at all."""
        with patch(
            'storage.auth_provider_store.AuthProviderStore.get_by_id',
            new_callable=AsyncMock,
            return_value=None,
        ):
            response = client.get(
                f'/oauth/{_TEST_IDP_PROVIDER_ID}/login', follow_redirects=False
            )
        assert response.status_code == 404


# ── GET /oauth/{id}/callback 404s for the integrated IDP's row ──────────


class TestOAuthV2CallbackRejectsIdp:
    def test_404_for_idp_provider(self, client):
        """404s on provider category alone, before any ``code``/``state``
        validation -- a GET callback for the integrated/password IDP is
        always wrong, regardless of what query params a caller sends."""
        with _available():
            response = client.get(
                f'/oauth/{_TEST_IDP_PROVIDER_ID}/callback',
                params={'code': 'x', 'state': 'y'},
                follow_redirects=False,
            )
        assert response.status_code == 404


# ── GET /oauth/idp/login (HTML form) ────────────────────────────────────


class TestIdpLoginForm:
    def test_serves_html_form(self, client):
        """When a super admin already exists, login renders normally."""
        with _available(has_password_super_admin=True):
            response = client.get(f'/oauth/{IDP_LOGIN_PATH}')
        assert response.status_code == 200
        assert 'text/html' in response.headers.get('content-type', '')
        assert 'email' in response.text.lower()
        assert 'password' in response.text.lower()
        assert 'Sign In' in response.text
        assert 'Development' not in response.text

    def test_404_when_unavailable(self, client):
        with patch(
            'server.routes.idp._get_integrated_idp_provider',
            new=AsyncMock(return_value=None),
        ):
            response = client.get(f'/oauth/{IDP_LOGIN_PATH}')
        assert response.status_code == 404

    def test_posts_to_login_path(self, client):
        with _available(has_password_super_admin=True):
            response = client.get(f'/oauth/{IDP_LOGIN_PATH}')
        assert f'/oauth/{IDP_LOGIN_PATH}' in response.text

    def test_no_signup_link_when_superadmin_exists(self, client):
        """Login is the *only* option once an admin account exists — no
        self-service sign-up link anywhere on the page."""
        with _available(has_password_super_admin=True):
            response = client.get(f'/oauth/{IDP_LOGIN_PATH}')
        assert f'/oauth/{IDP_SIGNUP_PATH}' not in response.text

    def test_shows_error_message(self, client):
        with _available(has_password_super_admin=True):
            response = client.get(
                f'/oauth/{IDP_LOGIN_PATH}', params={'error': 'invalid_credentials'}
            )
        assert 'Invalid email or password' in response.text

    def test_redirects_to_signup_when_no_superadmin(self, client):
        """No admin account yet — bootstrap (sign-up) is the only option."""
        with _available(has_password_super_admin=False):
            response = client.get(f'/oauth/{IDP_LOGIN_PATH}', follow_redirects=False)
        assert response.status_code == 302
        assert f'/oauth/{IDP_SIGNUP_PATH}' in response.headers['location']

    def test_redirect_to_signup_forwards_redirect_url(self, client):
        with _available(has_password_super_admin=False):
            response = client.get(
                f'/oauth/{IDP_LOGIN_PATH}',
                params={'redirect_url': '/dashboard'},
                follow_redirects=False,
            )
        assert 'redirect_url=%2Fdashboard' in response.headers['location']

    def test_cloud_shows_login_when_no_password_superadmin(self, client):
        with _available(has_password_super_admin=False, deployment_mode='cloud'):
            response = client.get(f'/oauth/{IDP_LOGIN_PATH}')

        assert response.status_code == 200
        assert 'Sign In' in response.text
        assert 'Create Admin Account' not in response.text
        assert 'confirm_password' not in response.text


# ── GET /oauth/idp/signup (HTML form) ───────────────────────────────────


class TestIdpSignupForm:
    def test_serves_html_form(self, client):
        """While no super admin exists, sign-up (bootstrap) renders normally."""
        with _available(has_password_super_admin=False):
            response = client.get(f'/oauth/{IDP_SIGNUP_PATH}')
        assert response.status_code == 200
        assert 'confirm_password' in response.text
        assert 'Create Admin Account' in response.text
        assert 'Development' not in response.text

    def test_says_account_is_separate_from_customer_center_login(self, client):
        """The installer has just used a Customer Center login to get the
        license key, so the form says this account is not that one."""
        # Arrange: a new installation, where sign-up is the form shown.
        with _available(has_password_super_admin=False):
            # Act
            response = client.get(f'/oauth/{IDP_SIGNUP_PATH}')

        # Assert
        assert 'separate from your Customer Center login' in response.text

    def test_404_when_unavailable(self, client):
        with patch(
            'server.routes.idp._get_integrated_idp_provider',
            new=AsyncMock(return_value=None),
        ):
            response = client.get(f'/oauth/{IDP_SIGNUP_PATH}')
        assert response.status_code == 404

    def test_no_login_link_while_bootstrapping(self, client):
        """Sign-up is the *only* option pre-bootstrap — no login link."""
        with _available(has_password_super_admin=False):
            response = client.get(f'/oauth/{IDP_SIGNUP_PATH}')
        assert f'/oauth/{IDP_LOGIN_PATH}' not in response.text

    def test_redirects_to_login_when_superadmin_exists(self, client):
        """An admin account already exists — sign-up is unreachable; the
        only option is to log in."""
        with _available(has_password_super_admin=True):
            response = client.get(f'/oauth/{IDP_SIGNUP_PATH}', follow_redirects=False)
        assert response.status_code == 302
        assert f'/oauth/{IDP_LOGIN_PATH}' in response.headers['location']

    def test_redirect_to_login_forwards_redirect_url(self, client):
        with _available(has_password_super_admin=True):
            response = client.get(
                f'/oauth/{IDP_SIGNUP_PATH}',
                params={'redirect_url': '/dashboard'},
                follow_redirects=False,
            )
        assert 'redirect_url=%2Fdashboard' in response.headers['location']

    def test_cloud_redirects_to_login_when_no_password_superadmin(self, client):
        with _available(has_password_super_admin=False, deployment_mode='cloud'):
            response = client.get(f'/oauth/{IDP_SIGNUP_PATH}', follow_redirects=False)

        assert response.status_code == 302
        assert f'/oauth/{IDP_LOGIN_PATH}' in response.headers['location']


# ── POST /oauth/idp/signup ──────────────────────────────────────────────


class TestIdpSignup:
    def test_404_when_unavailable(self, client):
        with patch(
            'server.routes.idp._get_integrated_idp_provider',
            new=AsyncMock(return_value=None),
        ):
            response = client.post(
                f'/oauth/{IDP_SIGNUP_PATH}',
                data={
                    'email': 'dev@example.com',
                    'password': 'password123',
                    'confirm_password': 'password123',
                },
            )
        assert response.status_code == 404

    def test_password_mismatch_redirects_with_error(self, client):
        with _available(has_password_super_admin=False):
            response = client.post(
                f'/oauth/{IDP_SIGNUP_PATH}',
                data={
                    'email': 'dev@example.com',
                    'password': 'password123',
                    'confirm_password': 'different123',
                },
                follow_redirects=False,
            )
        assert response.status_code == 302
        location = response.headers['location']
        assert IDP_SIGNUP_PATH in location
        query = parse_qs(urlparse(location).query)
        assert query['error'] == ['password_mismatch']

    def test_password_too_short_redirects_with_error(self, client):
        with _available(has_password_super_admin=False):
            response = client.post(
                f'/oauth/{IDP_SIGNUP_PATH}',
                data={
                    'email': 'dev@example.com',
                    'password': 'short',
                    'confirm_password': 'short',
                },
                follow_redirects=False,
            )
        assert response.status_code == 302
        query = parse_qs(urlparse(response.headers['location']).query)
        assert query['error'] == ['password_too_short']

    def test_email_taken_redirects_with_error(self, client):
        existing = _mock_user(email='dev@example.com', password_hash='existing_hash')
        with (
            _available(has_password_super_admin=False),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=existing,
            ),
        ):
            response = client.post(
                f'/oauth/{IDP_SIGNUP_PATH}',
                data={
                    'email': 'dev@example.com',
                    'password': 'password123',
                    'confirm_password': 'password123',
                },
                follow_redirects=False,
            )
        assert response.status_code == 302
        query = parse_qs(urlparse(response.headers['location']).query)
        assert query['error'] == ['email_taken']

    def test_claims_existing_passwordless_account(self, client):
        """Sign-up on an existing user with ``password_hash=None`` sets the
        password and completes login instead of rejecting with ``email_taken``
        or creating a duplicate account. Covers both a plain
        OAuth-provisioned user and a super admin who already has the role
        but was never given a password (e.g. backfilled by migration 138) —
        ``idp`` treats them identically; only ``UserStore
        .has_super_admin_with_password()`` cares about the role.
        """
        user_id = derive_idp_user_id('dev@example.com')
        existing = _mock_user(
            user_id=user_id, email='dev@example.com', password_hash=None
        )

        with (
            _available(has_password_super_admin=False),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=existing,
            ),
            patch(
                'server.routes.idp._set_password_hash',
                new_callable=AsyncMock,
            ) as mock_set_hash,
            patch(
                'server.routes.idp.UserStore.grant_super_admin',
                new_callable=AsyncMock,
                return_value=existing,
            ) as mock_grant,
            patch(
                'server.routes.idp.UserStore.create_user',
                new_callable=AsyncMock,
            ) as mock_create,
            _patch_complete_login() as mock_complete,
        ):
            mock_complete.return_value = RedirectResponse('/', status_code=302)
            client.post(
                f'/oauth/{IDP_SIGNUP_PATH}',
                data={
                    'email': 'dev@example.com',
                    'password': 'password123',
                    'confirm_password': 'password123',
                },
                follow_redirects=False,
            )

        # Password was set and the super-admin role granted on the existing
        # user, no new user created.
        mock_set_hash.assert_awaited_once()
        assert mock_set_hash.call_args.args[0] == str(existing.id)
        mock_grant.assert_awaited_once_with(str(existing.id))
        mock_create.assert_not_awaited()
        mock_complete.assert_awaited_once()
        assert mock_complete.call_args.kwargs['is_new_user'] is False
        assert mock_complete.call_args.kwargs['user'] is existing

    def test_claim_grants_super_admin_when_existing_user_lacks_role(self, client):
        """Claiming an existing passwordless *non-admin* account (e.g. a
        plain OAuth-provisioned user becoming the first admin) grants the
        super-admin role as part of completing the bootstrap, not just the
        password."""
        existing = _mock_user(email='dev@example.com', password_hash=None)
        granted = _mock_user(email='dev@example.com', password_hash=None)

        with (
            _available(has_password_super_admin=False),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=existing,
            ),
            patch(
                'server.routes.idp._set_password_hash',
                new_callable=AsyncMock,
            ),
            patch(
                'server.routes.idp.UserStore.grant_super_admin',
                new_callable=AsyncMock,
                return_value=granted,
            ) as mock_grant,
            _patch_complete_login() as mock_complete,
        ):
            mock_complete.return_value = RedirectResponse('/', status_code=302)
            client.post(
                f'/oauth/{IDP_SIGNUP_PATH}',
                data={
                    'email': 'dev@example.com',
                    'password': 'password123',
                    'confirm_password': 'password123',
                },
                follow_redirects=False,
            )

        mock_grant.assert_awaited_once_with(str(existing.id))
        mock_complete.assert_awaited_once()
        # The (now super-admin) user returned by grant_super_admin is what
        # gets passed through to complete the login, not the stale `existing`.
        assert mock_complete.call_args.kwargs['user'] is granted

    def test_claim_grant_failure_returns_500(self, client):
        """If granting the role on the claimed account fails (e.g. the user
        was deleted concurrently), fail loudly instead of silently logging
        someone in without the super-admin role this flow promises."""
        existing = _mock_user(email='dev@example.com', password_hash=None)

        with (
            _available(has_password_super_admin=False),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=existing,
            ),
            patch(
                'server.routes.idp._set_password_hash',
                new_callable=AsyncMock,
            ),
            patch(
                'server.routes.idp.UserStore.grant_super_admin',
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            response = client.post(
                f'/oauth/{IDP_SIGNUP_PATH}',
                data={
                    'email': 'dev@example.com',
                    'password': 'password123',
                    'confirm_password': 'password123',
                },
            )
        assert response.status_code == 500

    def test_creates_user_and_hashes_password(self, client):
        user_id = derive_idp_user_id('dev@example.com')
        mock_user = _mock_user(user_id=user_id, accepted_tos=None)

        with (
            _available(has_password_super_admin=False),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                'server.routes.idp.UserStore.get_user_by_email',
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                'server.routes.idp.UserStore.create_user',
                new_callable=AsyncMock,
                return_value=mock_user,
            ) as mock_create,
            patch(
                'server.routes.idp._set_password_hash',
                new_callable=AsyncMock,
            ) as mock_set_hash,
            _patch_complete_login() as mock_complete,
        ):
            mock_complete.return_value = RedirectResponse('/', status_code=302)
            client.post(
                f'/oauth/{IDP_SIGNUP_PATH}',
                data={
                    'email': 'dev@example.com',
                    'password': 'password123',
                    'confirm_password': 'password123',
                },
                follow_redirects=False,
            )

        mock_create.assert_awaited_once()
        assert mock_create.call_args.args[0] == user_id
        mock_set_hash.assert_awaited_once()
        assert mock_set_hash.call_args.args[0] == user_id
        mock_complete.assert_awaited_once()
        assert mock_complete.call_args.kwargs['is_new_user'] is True
        assert mock_complete.call_args.kwargs['user'] is mock_user

    def test_the_first_admin_password_is_recorded_in_the_audit_log(self, client):
        # Arrange: an account that has no password yet claims the sign-up.
        existing = _mock_user(password_hash=None)
        with (
            _available(has_password_super_admin=False),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=existing,
            ),
            patch('server.routes.idp._set_password_hash', new_callable=AsyncMock),
            patch(
                'server.routes.idp.UserStore.grant_super_admin',
                new_callable=AsyncMock,
                return_value=existing,
            ),
            _patch_complete_login() as mock_complete,
        ):
            mock_complete.return_value = RedirectResponse('/', status_code=302)

            # Act
            client.post(
                f'/oauth/{IDP_SIGNUP_PATH}',
                data={
                    'email': 'dev@example.com',
                    'password': 'password123',
                    'confirm_password': 'password123',
                },
                follow_redirects=False,
            )

        # Assert: the completed login records the password with the sign-in.
        assert mock_complete.call_args.kwargs['password_set'] is True

    @pytest.mark.parametrize(
        'super_admin_emails',
        [frozenset(), frozenset({'dev@example.com'})],
        ids=['first_user', 'listed_in_super_admin_emails'],
    )
    def test_a_new_first_admin_is_recorded_in_the_audit_log(
        self, client, super_admin_emails
    ):
        # Arrange: the first user of an install, or a user listed in
        # SUPER_ADMIN_EMAILS, is created with the super role.
        user = _mock_user(user_id=derive_idp_user_id('dev@example.com'))
        user.role_id = 2
        with (
            _available(has_password_super_admin=False),
            patch('server.routes.idp.SUPER_ADMIN_EMAILS', super_admin_emails),
            patch('storage.user_store.SUPER_ADMIN_EMAILS', super_admin_emails),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                'server.routes.idp.UserStore.get_user_by_email',
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                'server.routes.idp.UserStore.create_user',
                new_callable=AsyncMock,
                return_value=user,
            ),
            patch('server.routes.idp._set_password_hash', new_callable=AsyncMock),
            _patch_audit_log() as mock_record,
            _patch_complete_login() as mock_complete,
        ):
            mock_complete.return_value = RedirectResponse('/', status_code=302)

            # Act
            client.post(
                f'/oauth/{IDP_SIGNUP_PATH}',
                data={
                    'email': 'dev@example.com',
                    'password': 'password123',
                    'confirm_password': 'password123',
                },
                follow_redirects=False,
            )

        # Assert: nobody is signed in yet, so the new user is the actor.
        assert _recorded_actions(mock_record) == [
            'user.created',
            'instance.super_admin.granted',
        ]
        for recorded in mock_record.await_args_list:
            assert recorded.kwargs['signing_in'] is user
            assert recorded.kwargs['org_id'] is None
            assert recorded.kwargs['target_name'] == 'dev@example.com'

    @pytest.mark.parametrize(
        ('role_before', 'recorded'),
        [(None, ['instance.super_admin.granted']), (2, [])],
        ids=['granted_now', 'already_super_admin'],
    )
    def test_claiming_an_account_records_the_super_admin_grant_only_when_it_is_new(
        self, client, role_before, recorded
    ):
        # Arrange
        existing = _mock_user(email='dev@example.com', password_hash=None)
        existing.role_id = role_before
        granted = _mock_user(email='dev@example.com', password_hash=None)
        granted.role_id = 2
        with (
            _available(has_password_super_admin=False),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=existing,
            ),
            patch('server.routes.idp._set_password_hash', new_callable=AsyncMock),
            patch(
                'server.routes.idp.UserStore.grant_super_admin',
                new_callable=AsyncMock,
                return_value=granted,
            ),
            _patch_audit_log() as mock_record,
            _patch_complete_login() as mock_complete,
        ):
            mock_complete.return_value = RedirectResponse('/', status_code=302)

            # Act
            client.post(
                f'/oauth/{IDP_SIGNUP_PATH}',
                data={
                    'email': 'dev@example.com',
                    'password': 'password123',
                    'confirm_password': 'password123',
                },
                follow_redirects=False,
            )

        # Assert
        assert _recorded_actions(mock_record) == recorded

    def test_create_user_failure_returns_500(self, client):
        with (
            _available(has_password_super_admin=False),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                'server.routes.idp.UserStore.get_user_by_email',
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                'server.routes.idp.UserStore.create_user',
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            response = client.post(
                f'/oauth/{IDP_SIGNUP_PATH}',
                data={
                    'email': 'dev@example.com',
                    'password': 'password123',
                    'confirm_password': 'password123',
                },
            )
        assert response.status_code == 500

    def test_blocked_when_password_super_admin_already_exists(self, client):
        """Sign-up is bootstrap-only: once an admin can already log in with a
        password, POSTing to sign-up (even with valid input) is rejected —
        redirected to login with an explanatory error, instead of creating
        another account."""
        with _available(has_password_super_admin=True):
            response = client.post(
                f'/oauth/{IDP_SIGNUP_PATH}',
                data={
                    'email': 'someone-else@example.com',
                    'password': 'password123',
                    'confirm_password': 'password123',
                },
                follow_redirects=False,
            )
        assert response.status_code == 302
        location = response.headers['location']
        assert IDP_LOGIN_PATH in location
        query = parse_qs(urlparse(location).query)
        assert query['error'] == ['superadmin_exists']

    def test_cloud_signup_post_redirects_without_creating_admin(self, client):
        with (
            _available(has_password_super_admin=False, deployment_mode='cloud'),
            patch(
                'server.routes.idp.UserStore.create_user',
                new_callable=AsyncMock,
            ) as mock_create,
            patch(
                'server.routes.idp.UserStore.grant_super_admin',
                new_callable=AsyncMock,
            ) as mock_grant,
        ):
            response = client.post(
                f'/oauth/{IDP_SIGNUP_PATH}',
                data={
                    'email': 'seeded@example.com',
                    'password': 'password123',
                    'confirm_password': 'password123',
                },
                follow_redirects=False,
            )

        assert response.status_code == 302
        assert f'/oauth/{IDP_LOGIN_PATH}' in response.headers['location']
        mock_create.assert_not_awaited()
        mock_grant.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_first_super_admin_is_sent_to_the_install_wizard(
        self, app, async_session_maker
    ):
        """On a clean install ``create_user`` records the first account as the
        instance's setup user. Sign-up must then land on ``/install`` (the
        first-install wizard), not on the default page (OHE-3560).

        TOS acceptance is no longer auto-granted for the integrated IDP, so
        this exercises the install-wizard redirect in isolation by giving
        the user an already-accepted TOS -- the detour to ``/accept-tos``
        for a not-yet-accepted user is covered separately by
        ``test_redirects_to_accept_tos_when_not_yet_accepted``.
        """
        from datetime import datetime, timezone

        # Arrange: a brand-new account that ``create_user`` made the setup user.
        user_id = derive_idp_user_id('dev@example.com')
        new_user = _mock_user(
            user_id=user_id,
            email='dev@example.com',
            accepted_tos=datetime.now(timezone.utc),
        )
        async with async_session_maker() as session:
            session.add(
                InstanceSettings(
                    id=1, setup_user_id=uuid.UUID(user_id), wizard_completed=False
                )
            )
            await session.commit()

        with (
            _available(has_password_super_admin=False),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                'server.routes.idp.UserStore.get_user_by_email',
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                'server.routes.idp.UserStore.create_user',
                new_callable=AsyncMock,
                return_value=new_user,
            ),
            patch('server.routes.idp._set_password_hash', new_callable=AsyncMock),
            patch('server.routes.idp.UserStore.record_login', new_callable=AsyncMock),
            patch(
                'server.routes.idp.DefaultOrgBootstrapService.apply_for_user',
                new_callable=AsyncMock,
                return_value=(new_user, None, MembershipOutcome.UNCHANGED),
            ),
            patch('server.routes.idp._track_idp_login', new_callable=AsyncMock),
            patch('server.routes.idp._set_idp_cookie'),
            patch('server.routes.idp.get_web_url', return_value='http://testserver'),
            # The real post-auth destination check reads ``instance_settings``.
            patch('server.routes.auth.a_session_maker', async_session_maker),
            patch('server.routes.auth.ENABLE_SUPER_ADMIN', True),
        ):
            # Act
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url='http://testserver'
            ) as client:
                response = await client.post(
                    f'/oauth/{IDP_SIGNUP_PATH}',
                    data={
                        'email': 'dev@example.com',
                        'password': 'password123',
                        'confirm_password': 'password123',
                    },
                    follow_redirects=False,
                )

        # Assert
        assert response.status_code == 302
        assert response.headers['location'] == 'http://testserver/install'


# ── POST /oauth/idp/login ───────────────────────────────────────────────


class TestIdpLogin:
    def test_404_when_unavailable(self, client):
        with patch(
            'server.routes.idp._get_integrated_idp_provider',
            new=AsyncMock(return_value=None),
        ):
            response = client.post(
                f'/oauth/{IDP_LOGIN_PATH}',
                data={'email': 'dev@example.com', 'password': 'password123'},
            )
        assert response.status_code == 404

    def test_redirects_to_signup_when_no_password_super_admin(self, client):
        """No admin can log in with a password yet — login can't succeed for
        anyone, so the bootstrap (sign-up) form is where the request is sent
        instead."""
        with _available(has_password_super_admin=False):
            response = client.post(
                f'/oauth/{IDP_LOGIN_PATH}',
                data={'email': 'dev@example.com', 'password': 'password123'},
                follow_redirects=False,
            )
        assert response.status_code == 302
        assert f'/oauth/{IDP_SIGNUP_PATH}' in response.headers['location']

    def test_unknown_email_redirects_with_error(self, client):
        with (
            _available(),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                'server.routes.idp.UserStore.get_user_by_email',
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            response = client.post(
                f'/oauth/{IDP_LOGIN_PATH}',
                data={'email': 'dev@example.com', 'password': 'password123'},
                follow_redirects=False,
            )
        assert response.status_code == 302
        query = parse_qs(urlparse(response.headers['location']).query)
        assert query['error'] == ['invalid_credentials']

    def test_wrong_password_redirects_with_error(self, client):
        mock_user = _mock_user(password_hash=hash_password('correct-password'))
        with (
            _available(),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=mock_user,
            ),
        ):
            response = client.post(
                f'/oauth/{IDP_LOGIN_PATH}',
                data={'email': 'dev@example.com', 'password': 'wrong-password'},
                follow_redirects=False,
            )
        assert response.status_code == 302
        query = parse_qs(urlparse(response.headers['location']).query)
        assert query['error'] == ['invalid_credentials']

    def test_a_wrong_password_is_recorded_in_the_audit_log(self, client):
        # Arrange
        mock_user = _mock_user(password_hash=hash_password('correct-password'))
        with (
            _available(),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=mock_user,
            ),
            patch(
                'server.routes.idp.record_sign_in_refused', new_callable=AsyncMock
            ) as mock_refused,
        ):
            # Act
            client.post(
                f'/oauth/{IDP_LOGIN_PATH}',
                data={'email': 'dev@example.com', 'password': 'wrong-password'},
                follow_redirects=False,
            )

        # Assert: the account and the reason are recorded, the password is not.
        mock_refused.assert_awaited_once_with(
            ANY,
            'Password Login',
            'invalid_credentials',
            user=mock_user,
            email='dev@example.com',
        )

    def test_a_disabled_account_is_recorded_as_a_refused_sign_in(self, client):
        # Arrange: the password is right, but the account is disabled.
        mock_user = _mock_user(password_hash=hash_password('correct-password'))
        mock_user.is_disabled = True
        with (
            _available(),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=mock_user,
            ),
            patch(
                'server.routes.idp.record_sign_in_refused', new_callable=AsyncMock
            ) as mock_refused,
            patch(
                'server.routes.idp.record_auth_event', new_callable=AsyncMock
            ) as mock_recorded,
        ):
            # Act
            response = client.post(
                f'/oauth/{IDP_LOGIN_PATH}',
                data={'email': 'dev@example.com', 'password': 'correct-password'},
                follow_redirects=False,
            )

        # Assert
        assert response.headers['location'].endswith('/login?account_disabled=true')
        mock_refused.assert_awaited_once_with(
            ANY, 'Password Login', 'account_disabled', user=mock_user
        )
        mock_recorded.assert_not_awaited()

    def test_no_password_set_redirects_with_error(self, client):
        """A user with no ``password_hash`` (e.g. legacy/real-IDP row) can't
        log in via the dev IDP, regardless of what password is guessed."""
        mock_user = _mock_user(password_hash=None)
        with (
            _available(),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=mock_user,
            ),
        ):
            response = client.post(
                f'/oauth/{IDP_LOGIN_PATH}',
                data={'email': 'dev@example.com', 'password': 'anything'},
                follow_redirects=False,
            )
        assert response.status_code == 302
        query = parse_qs(urlparse(response.headers['location']).query)
        assert query['error'] == ['invalid_credentials']

    def test_correct_password_logs_in(self, client):
        mock_user = _mock_user(password_hash=hash_password('correct-password'))
        with (
            _available(),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=mock_user,
            ),
            _patch_complete_login() as mock_complete,
        ):
            mock_complete.return_value = RedirectResponse('/', status_code=302)
            response = client.post(
                f'/oauth/{IDP_LOGIN_PATH}',
                data={'email': 'dev@example.com', 'password': 'correct-password'},
                follow_redirects=False,
            )
        mock_complete.assert_awaited_once()
        assert mock_complete.call_args.kwargs['is_new_user'] is False
        assert mock_complete.call_args.kwargs['user'] is mock_user
        assert response.status_code == 302

    def test_cloud_correct_password_logs_in_without_password_superadmin(self, client):
        mock_user = _mock_user(password_hash=hash_password('correct-password'))
        with (
            _available(has_password_super_admin=False, deployment_mode='cloud'),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=mock_user,
            ),
            _patch_complete_login() as mock_complete,
        ):
            mock_complete.return_value = RedirectResponse('/', status_code=302)
            response = client.post(
                f'/oauth/{IDP_LOGIN_PATH}',
                data={'email': 'dev@example.com', 'password': 'correct-password'},
                follow_redirects=False,
            )

        mock_complete.assert_awaited_once()
        assert mock_complete.call_args.kwargs['user'] is mock_user
        assert response.status_code == 302

    def test_falls_back_to_email_lookup(self, client):
        """A user found by email (not the derived id) can still log in."""
        mock_user = _mock_user(password_hash=hash_password('correct-password'))
        with (
            _available(),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                'server.routes.idp.UserStore.get_user_by_email',
                new_callable=AsyncMock,
                return_value=mock_user,
            ),
            _patch_complete_login() as mock_complete,
        ):
            mock_complete.return_value = RedirectResponse('/', status_code=302)
            client.post(
                f'/oauth/{IDP_LOGIN_PATH}',
                data={'email': 'dev@example.com', 'password': 'correct-password'},
                follow_redirects=False,
            )
        mock_complete.assert_awaited_once()


# ── permitted_email_patterns ──────────────────────────────────────────


_E2E_ONLY = PasswordProviderDetails(permitted_email_patterns=['e2e-*@example.com'])


class TestPermitsEmail:
    def test_unrestricted_by_default(self):
        assert PasswordProviderDetails().permits_email('anyone@anywhere.com')

    def test_empty_list_normalizes_to_unrestricted(self):
        details = PasswordProviderDetails(permitted_email_patterns=[])
        assert details.permitted_email_patterns is None
        assert details.permits_email('anyone@anywhere.com')

    def test_glob_match_is_case_insensitive_and_trimmed(self):
        details = PasswordProviderDetails(
            permitted_email_patterns=[' E2E-*@Example.com ']
        )
        assert details.permitted_email_patterns == ['e2e-*@example.com']
        assert details.permits_email(' E2E-Bot-1@EXAMPLE.com ')

    def test_non_matching_email_rejected(self):
        assert not _E2E_ONLY.permits_email('alice@example.com')
        assert not _E2E_ONLY.permits_email('e2e-bot@other.com')

    def test_pattern_must_match_whole_email(self):
        assert not _E2E_ONLY.permits_email('xe2e-bot@example.com.evil.com')

    def test_any_pattern_may_match(self):
        details = PasswordProviderDetails(
            permitted_email_patterns=['a@example.com', 'b@example.com']
        )
        assert details.permits_email('b@example.com')
        assert not details.permits_email('c@example.com')

    def test_email_with_multiple_at_signs_rejected(self):
        details = PasswordProviderDetails(permitted_email_patterns=['*@example.com'])
        assert details.permits_email('bot@example.com')
        assert not details.permits_email('bot@evil.com@example.com')

    def test_blank_pattern_rejected(self):
        with pytest.raises(ValueError):
            PasswordProviderDetails(permitted_email_patterns=['e2e-*@example.com', ' '])

    def test_non_list_rejected(self):
        with pytest.raises(ValueError):
            PasswordProviderDetails(permitted_email_patterns='e2e-*@example.com')

    def test_round_trips_through_discriminated_union(self):
        dumped = _E2E_ONLY.model_dump(mode='json')
        assert dumped['kind'] == 'PasswordProviderDetails'
        restored = PasswordProviderDetails.model_validate(dumped)
        assert restored.permitted_email_patterns == ['e2e-*@example.com']


class TestIdpLoginPermittedEmailPatterns:
    def test_non_permitted_email_rejected_before_credentials_checked(self, client):
        with (
            _available(details=_E2E_ONLY),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
            ) as mock_get_by_id,
            _patch_complete_login() as mock_complete,
        ):
            response = client.post(
                f'/oauth/{IDP_LOGIN_PATH}',
                data={'email': 'alice@example.com', 'password': 'correct-password'},
                follow_redirects=False,
            )
        assert response.status_code == 302
        query = parse_qs(urlparse(response.headers['location']).query)
        assert query['error'] == ['email_not_permitted']
        mock_get_by_id.assert_not_awaited()
        mock_complete.assert_not_awaited()

    def test_a_non_permitted_email_is_recorded_in_the_audit_log(self, client):
        # Arrange
        with (
            _available(details=_E2E_ONLY),
            patch(
                'server.routes.idp.record_sign_in_refused', new_callable=AsyncMock
            ) as mock_refused,
        ):
            # Act
            client.post(
                f'/oauth/{IDP_LOGIN_PATH}',
                data={'email': 'alice@example.com', 'password': 'correct-password'},
                follow_redirects=False,
            )

        # Assert
        mock_refused.assert_awaited_once_with(
            ANY, 'Password Login', 'email_not_permitted', email='alice@example.com'
        )

    def test_permitted_email_logs_in(self, client):
        mock_user = _mock_user(
            email='e2e-bot@example.com',
            password_hash=hash_password('correct-password'),
        )
        with (
            _available(details=_E2E_ONLY),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=mock_user,
            ),
            _patch_complete_login() as mock_complete,
        ):
            mock_complete.return_value = RedirectResponse('/', status_code=302)
            client.post(
                f'/oauth/{IDP_LOGIN_PATH}',
                data={'email': 'E2E-Bot@example.com', 'password': 'correct-password'},
                follow_redirects=False,
            )
        mock_complete.assert_awaited_once()
        assert mock_complete.call_args.kwargs['user'] is mock_user

    def test_signup_rejects_non_permitted_email(self, client):
        with (
            _available(has_password_super_admin=False, details=_E2E_ONLY),
            patch(
                'server.routes.idp.UserStore.create_user',
                new_callable=AsyncMock,
            ) as mock_create,
        ):
            response = client.post(
                f'/oauth/{IDP_SIGNUP_PATH}',
                data={
                    'email': 'alice@example.com',
                    'password': 'password123',
                    'confirm_password': 'password123',
                },
                follow_redirects=False,
            )
        query = parse_qs(urlparse(response.headers['location']).query)
        assert query['error'] == ['email_not_permitted']
        mock_create.assert_not_awaited()

    def test_signup_rejects_email_not_in_super_admin_emails(self, client):
        with (
            _available(has_password_super_admin=False),
            patch(
                'server.routes.idp.SUPER_ADMIN_EMAILS', frozenset({'boss@example.com'})
            ),
            patch(
                'storage.user_store.SUPER_ADMIN_EMAILS', frozenset({'boss@example.com'})
            ),
            patch(
                'server.routes.idp.UserStore.create_user',
                new_callable=AsyncMock,
            ) as mock_create,
        ):
            response = client.post(
                f'/oauth/{IDP_SIGNUP_PATH}',
                data={
                    'email': 'alice@example.com',
                    'password': 'password123',
                    'confirm_password': 'password123',
                },
                follow_redirects=False,
            )
        query = parse_qs(urlparse(response.headers['location']).query)
        assert query['error'] == ['email_not_permitted']
        mock_create.assert_not_awaited()

    def test_invite_accept_rejects_non_permitted_email(self, client, jwt_svc):
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('alice@example.com')
            with (
                _available(details=_E2E_ONLY),
                patch(
                    'server.routes.idp._set_password_hash',
                    new_callable=AsyncMock,
                ) as mock_set_password,
            ):
                response = client.post(
                    f'/oauth/{IDP_INVITE_PATH}',
                    data={
                        'token': token,
                        'password': 'password123',
                        'confirm_password': 'password123',
                    },
                    follow_redirects=False,
                )
        query = parse_qs(urlparse(response.headers['location']).query)
        assert query['error'] == ['email_not_permitted']
        mock_set_password.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_invitation_link_not_offered_for_non_permitted_email(self, jwt_svc):
        with (
            _available(details=_E2E_ONLY),
            _patch_jwt_service(jwt_svc),
            patch('server.routes.idp.get_web_url', return_value='http://testserver'),
        ):
            url = await idp.signup_link_url_for_invitation(
                MagicMock(), 'alice@example.com', 'inv-token-123', _in_one_day()
            )
        assert url is None


# ── _complete_idp_login — shared post-auth steps ──────────────────────


class TestCompleteIdpLogin:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'email,expect_grant', [('Boss@Example.com', True), ('alice@example.com', False)]
    )
    async def test_grants_super_admin_to_listed_email(self, email, expect_grant):
        mock_user = _mock_user(user_id=derive_idp_user_id(email), email=email)

        with (
            patch(
                'storage.user_store.SUPER_ADMIN_EMAILS', frozenset({'boss@example.com'})
            ),
            patch(
                'server.routes.idp.UserStore.grant_super_admin',
                new_callable=AsyncMock,
            ) as mock_grant,
            patch('server.routes.idp.UserStore.record_login', new_callable=AsyncMock),
            patch('server.routes.idp._track_idp_login', new_callable=AsyncMock),
            patch('server.routes.idp._set_idp_cookie'),
            patch('server.routes.idp.get_web_url', return_value='http://testserver'),
            patch(
                'server.routes.idp._get_integrated_idp_provider',
                new=AsyncMock(return_value=_fake_integrated_idp_provider()),
            ),
        ):
            await idp._complete_idp_login(
                request=MagicMock(),
                user=mock_user,
                is_new_user=False,
                email=email.lower(),
                redirect_url='',
            )

        if expect_grant:
            mock_grant.assert_awaited_once_with(str(mock_user.id))
        else:
            mock_grant.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_redirects_to_accept_tos_when_not_yet_accepted(self):
        """TOS is no longer auto-accepted for the integrated IDP: a user who
        hasn't accepted it yet is detoured to ``/accept-tos`` (mirroring
        ``oauth_v2_callback`` / ``saml_acs``), and the install-wizard
        redirect logic in ``_get_post_auth_redirect`` must not run
        yet -- it only runs once TOS is actually accepted, via
        ``POST /api/accept_tos``.
        """
        user_id = derive_idp_user_id('dev@example.com')
        mock_user = _mock_user(user_id=user_id, accepted_tos=None)
        request = MagicMock()

        with (
            patch(
                'server.routes.idp.UserStore.record_login',
                new_callable=AsyncMock,
            ),
            patch(
                'server.routes.idp.DefaultOrgBootstrapService.apply_for_user',
                new_callable=AsyncMock,
                return_value=(mock_user, None, MembershipOutcome.UNCHANGED),
            ),
            patch(
                'server.routes.idp._track_idp_login',
                new_callable=AsyncMock,
            ),
            patch(
                'server.routes.auth._get_post_auth_redirect',
                new_callable=AsyncMock,
                return_value='http://testserver/',
            ) as mock_post_auth_redirect,
            patch('server.routes.idp._set_idp_cookie') as mock_set_cookie,
            patch(
                'server.routes.idp.get_web_url',
                return_value='http://testserver',
            ),
            patch(
                'server.routes.idp._get_integrated_idp_provider',
                new=AsyncMock(return_value=_fake_integrated_idp_provider()),
            ),
        ):
            response = await idp._complete_idp_login(
                request=request,
                user=mock_user,
                is_new_user=True,
                email='dev@example.com',
                redirect_url='',
            )
        mock_post_auth_redirect.assert_not_awaited()
        assert response.status_code == 302
        assert response.headers['location'] == (
            'http://testserver/accept-tos?redirect_url=%2F'
        )
        assert mock_set_cookie.call_args.kwargs['accepted_tos'] is False

    @pytest.mark.asyncio
    async def test_tos_skip_if_already_accepted(self):
        from datetime import datetime, timezone

        user_id = derive_idp_user_id('dev@example.com')
        mock_user = _mock_user(user_id=user_id, accepted_tos=datetime.now(timezone.utc))
        request = MagicMock()

        with (
            patch(
                'server.routes.idp.UserStore.record_login',
                new_callable=AsyncMock,
            ),
            patch(
                'server.routes.idp._track_idp_login',
                new_callable=AsyncMock,
            ),
            patch(
                'server.routes.auth._get_post_auth_redirect',
                new_callable=AsyncMock,
                return_value='http://testserver/',
            ) as mock_post_auth_redirect,
            patch('server.routes.idp._set_idp_cookie') as mock_set_cookie,
            patch(
                'server.routes.idp.get_web_url',
                return_value='http://testserver',
            ),
            patch(
                'server.routes.idp._get_integrated_idp_provider',
                new=AsyncMock(return_value=_fake_integrated_idp_provider()),
            ),
        ):
            response = await idp._complete_idp_login(
                request=request,
                user=mock_user,
                is_new_user=False,
                email='dev@example.com',
                redirect_url='',
            )
        mock_post_auth_redirect.assert_awaited_once()
        assert response.headers['location'] == 'http://testserver/'
        assert mock_set_cookie.call_args.kwargs['accepted_tos'] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('outcome', 'recorded'),
        [
            (MembershipOutcome.ADDED, [{'created': False}]),
            (MembershipOutcome.CREATED, [{'created': True}]),
            (MembershipOutcome.UNCHANGED, []),
        ],
    )
    async def test_records_joining_or_creating_the_default_org_in_the_audit_log(
        self, outcome, recorded
    ):
        mock_user = _mock_user(user_id=derive_idp_user_id('dev@example.com'))
        request, org = MagicMock(), MagicMock()

        with (
            patch('server.routes.idp.UserStore.record_login', new_callable=AsyncMock),
            patch(
                'server.routes.idp.DefaultOrgBootstrapService.apply_for_user',
                new_callable=AsyncMock,
                return_value=(mock_user, org, outcome),
            ),
            patch('server.routes.idp._track_idp_login', new_callable=AsyncMock),
            patch('server.routes.idp._set_idp_cookie'),
            patch('server.routes.idp.get_web_url', return_value='http://testserver'),
            patch(
                'server.routes.idp._get_integrated_idp_provider',
                new=AsyncMock(return_value=_fake_integrated_idp_provider()),
            ),
            patch(
                'server.routes.idp.record_default_org_change', new_callable=AsyncMock
            ) as mock_change,
        ):
            await idp._complete_idp_login(
                request=request,
                user=mock_user,
                is_new_user=True,
                email='dev@example.com',
                redirect_url='',
            )

        assert mock_change.await_args_list == [
            call(request, mock_user, org, **kwargs) for kwargs in recorded
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ('password_set', 'actions'),
        [
            (False, ['auth.login.succeeded']),
            (True, ['auth.password.set', 'auth.login.succeeded']),
        ],
    )
    async def test_records_the_sign_in_and_a_new_password_in_the_audit_log(
        self, password_set, actions
    ):
        # Arrange
        mock_user = _mock_user(user_id=derive_idp_user_id('dev@example.com'))
        request = MagicMock()

        with (
            patch('server.routes.idp.UserStore.record_login', new_callable=AsyncMock),
            patch('server.routes.idp._track_idp_login', new_callable=AsyncMock),
            patch('server.routes.idp._set_idp_cookie'),
            patch('server.routes.idp.get_web_url', return_value='http://testserver'),
            patch(
                'server.routes.idp._get_integrated_idp_provider',
                new=AsyncMock(return_value=_fake_integrated_idp_provider()),
            ),
            patch(
                'server.routes.idp.record_auth_event', new_callable=AsyncMock
            ) as mock_recorded,
        ):
            # Act
            await idp._complete_idp_login(
                request=request,
                user=mock_user,
                is_new_user=False,
                email='dev@example.com',
                redirect_url='',
                password_set=password_set,
            )

        # Assert: the sign-in comes last, and names the identity provider.
        assert [c.args[1] for c in mock_recorded.await_args_list] == actions
        assert mock_recorded.await_args == call(
            request,
            'auth.login.succeeded',
            mock_user,
            signing_in=True,
            provider='Password Login',
        )


# ── status endpoint ───────────────────────────────────────────────────────


class TestIdpStatus:
    def test_returns_enabled_true(self, client):
        with _available():
            response = client.get('/api/idp/status')
        assert response.status_code == 200
        assert response.json()['enabled'] is True

    def test_returns_enabled_false_on_cloud(self, client):
        with patch(
            'server.routes.idp._get_integrated_idp_provider',
            new=AsyncMock(return_value=None),
        ):
            response = client.get('/api/idp/status')
        assert response.status_code == 200
        assert response.json()['enabled'] is False


# ── has-password endpoint ───────────────────────────────────────────────


class TestIdpHasPassword:
    def test_404_when_idp_disabled(self, app, client):
        with (
            patch(
                'server.routes.idp._get_integrated_idp_provider',
                new=AsyncMock(return_value=None),
            ),
            _authenticated_as(app, 'user-1'),
        ):
            response = client.get('/api/idp/password')
        assert response.status_code == 404

    def test_401_when_not_authenticated(self, app, client):
        with _available(), _authenticated_as(app, None):
            response = client.get('/api/idp/password')
        assert response.status_code == 401

    def test_true_when_password_hash_set(self, app, client):
        mock_user = _mock_user(password_hash=hash_password('secret123'))
        with (
            _available(),
            _authenticated_as(app, 'user-1'),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=mock_user,
            ),
        ):
            response = client.get('/api/idp/password')
        assert response.status_code == 200
        assert response.json() == {'has_password': True}

    def test_false_when_no_password_hash(self, app, client):
        mock_user = _mock_user(password_hash=None)
        with (
            _available(),
            _authenticated_as(app, 'user-1'),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=mock_user,
            ),
        ):
            response = client.get('/api/idp/password')
        assert response.status_code == 200
        assert response.json() == {'has_password': False}

    def test_false_when_user_not_found(self, app, client):
        with (
            _available(),
            _authenticated_as(app, 'user-1'),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            response = client.get('/api/idp/password')
        assert response.status_code == 200
        assert response.json() == {'has_password': False}


# ── set-password endpoint ───────────────────────────────────────────────


class TestIdpSetPassword:
    @staticmethod
    def _post(client, **body):
        payload = {
            'new_password': 'new-password123',
            'confirm_password': 'new-password123',
            **body,
        }
        return client.post('/api/idp/password', json=payload)

    def test_404_when_idp_disabled(self, app, client):
        with (
            patch(
                'server.routes.idp._get_integrated_idp_provider',
                new=AsyncMock(return_value=None),
            ),
            _authenticated_as(app, 'user-1'),
        ):
            response = self._post(client)
        assert response.status_code == 404

    def test_401_when_not_authenticated(self, app, client):
        with _available(), _authenticated_as(app, None):
            response = self._post(client)
        assert response.status_code == 401

    def test_400_when_passwords_do_not_match(self, app, client):
        with _available(), _authenticated_as(app, 'user-1'):
            response = self._post(
                client,
                new_password='new-password123',
                confirm_password='different123',
            )
        assert response.status_code == 400
        assert 'match' in response.json()['detail']

    def test_400_when_new_password_too_short(self, app, client):
        with _available(), _authenticated_as(app, 'user-1'):
            response = self._post(
                client, new_password='short', confirm_password='short'
            )
        assert response.status_code == 400
        assert 'at least' in response.json()['detail']

    def test_404_when_user_not_found(self, app, client):
        with (
            _available(),
            _authenticated_as(app, 'user-1'),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            response = self._post(client)
        assert response.status_code == 404

    def test_400_when_current_password_missing_but_required(self, app, client):
        """A user with an existing password must supply the correct current
        one — omitting it is rejected, not treated as "no password yet"."""
        mock_user = _mock_user(password_hash=hash_password('correct-password'))
        with (
            _available(),
            _authenticated_as(app, 'user-1'),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=mock_user,
            ),
        ):
            response = self._post(client)
        assert response.status_code == 400
        assert 'incorrect' in response.json()['detail'].lower()

    def test_400_when_current_password_wrong(self, app, client):
        mock_user = _mock_user(password_hash=hash_password('correct-password'))
        with (
            _available(),
            _authenticated_as(app, 'user-1'),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=mock_user,
            ),
        ):
            response = self._post(client, current_password='wrong-password')
        assert response.status_code == 400
        assert 'incorrect' in response.json()['detail'].lower()

    def test_sets_password_when_none_exists(self, app, client):
        """First-time password setup — current_password is not required when
        the user has no ``password_hash`` yet (e.g. an OAuth-only account)."""
        mock_user = _mock_user(password_hash=None)
        with (
            _available(),
            _authenticated_as(app, 'user-1'),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=mock_user,
            ),
            patch(
                'server.routes.idp._set_password_hash',
                new_callable=AsyncMock,
            ) as mock_set_hash,
        ):
            response = self._post(client)
        assert response.status_code == 200
        mock_set_hash.assert_awaited_once()
        assert mock_set_hash.call_args.args[0] == 'user-1'

    def test_changes_password_with_correct_current_password(self, app, client):
        mock_user = _mock_user(password_hash=hash_password('correct-password'))
        with (
            _available(),
            _authenticated_as(app, 'user-1'),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=mock_user,
            ),
            patch(
                'server.routes.idp._set_password_hash',
                new_callable=AsyncMock,
            ) as mock_set_hash,
        ):
            response = self._post(client, current_password='correct-password')
        assert response.status_code == 200
        mock_set_hash.assert_awaited_once()

    @pytest.mark.parametrize(
        ('current_password', 'actions'),
        [('correct-password', ['auth.password.set']), ('wrong-password', [])],
    )
    def test_only_a_changed_password_is_recorded_in_the_audit_log(
        self, app, client, current_password, actions
    ):
        # Arrange
        mock_user = _mock_user(password_hash=hash_password('correct-password'))
        with (
            _available(),
            _authenticated_as(app, 'user-1'),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=mock_user,
            ),
            patch('server.routes.idp._set_password_hash', new_callable=AsyncMock),
            patch(
                'server.routes.idp.record_auth_event', new_callable=AsyncMock
            ) as mock_recorded,
        ):
            # Act
            self._post(client, current_password=current_password)

        # Assert
        assert mock_recorded.await_args_list == [
            call(ANY, action, mock_user) for action in actions
        ]

    def test_rate_limited(self, app, client):
        mock_user = _mock_user(password_hash=None)
        with (
            _available(),
            _authenticated_as(app, 'user-1'),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=mock_user,
            ),
            patch(
                'server.routes.idp.check_rate_limit_by_user_id',
                new_callable=AsyncMock,
                side_effect=HTTPException(status_code=429, detail='Too many requests'),
            ),
        ):
            response = self._post(client)
        assert response.status_code == 429


# ── sign-up link token helpers ──────────────────────────────────────────


class TestSignupLinkToken:
    def test_roundtrip(self, jwt_svc):
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com')
            link = idp._verify_signup_link_token(token)
        assert link.email == 'invitee@example.com'
        assert link.org_id is None

    def test_lowercases_email_on_create(self, jwt_svc):
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('Invitee@Example.COM')
            link = idp._verify_signup_link_token(token)
        assert link.email == 'invitee@example.com'

    def test_roundtrip_with_org_id(self, jwt_svc):
        org_id = uuid.uuid4()
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com', org_id=org_id)
            link = idp._verify_signup_link_token(token)
        assert link.email == 'invitee@example.com'
        assert link.org_id == org_id

    def test_role_defaults_to_member(self, jwt_svc):
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com')
            link = idp._verify_signup_link_token(token)
        assert link.role == 'member'

    def test_roundtrip_with_explicit_role(self, jwt_svc):
        org_id = uuid.uuid4()
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com', org_id=org_id, role='admin')
            link = idp._verify_signup_link_token(token)
        assert link.role == 'admin'
        assert link.org_id == org_id

    def test_roundtrip_with_superadmin_role(self, jwt_svc):
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com', role='superadmin')
            link = idp._verify_signup_link_token(token)
        assert link.role == 'superadmin'
        assert link.org_id is None

    def test_roundtrip_with_invitation_token(self, jwt_svc):
        """A link minted for an organization invitation carries that
        invitation's token, so accepting the link can accept the invitation."""
        with _patch_jwt_service(jwt_svc):
            token = _signup_token(
                'invitee@example.com', invitation_token='inv-token-123'
            )
            link = idp._verify_signup_link_token(token)
        assert link.invitation_token == 'inv-token-123'
        assert link.org_id is None
        assert link.role == 'member'

    def test_invitation_token_is_none_for_admin_minted_link(self, jwt_svc):
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com')
            link = idp._verify_signup_link_token(token)
        assert link.invitation_token is None

    def test_roundtrip_with_credential_state(self, jwt_svc):
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com', credential_state='abc')
            link = idp._verify_signup_link_token(token)
        assert link.credential_state == 'abc'

    def test_credential_state_is_none_for_a_link_minted_before_it_existed(
        self, jwt_svc
    ):
        with _patch_jwt_service(jwt_svc):
            link = idp._verify_signup_link_token(_signup_token('invitee@example.com'))
        assert link.credential_state is None

    def test_rejects_a_non_string_credential_state(self, jwt_svc):
        with _patch_jwt_service(jwt_svc):
            token = jwt_svc.create_jws_token(
                {
                    'purpose': idp._SIGNUP_LINK_PURPOSE,
                    'email': 'invitee@example.com',
                    'sv': 123,
                },
                audience=JwtAudience.SIGNUP_LINK,
            )
            with pytest.raises(ValueError):
                idp._verify_signup_link_token(token)

    def test_expires_in_sets_the_token_lifetime(self, jwt_svc):
        with _patch_jwt_service(jwt_svc):
            token = _signup_token(
                'invitee@example.com',
                credential_state='x',
                expires_in=timedelta(hours=2),
            )
        claims = pyjwt.decode(token, options={'verify_signature': False})
        assert claims['exp'] - claims['iat'] == 2 * 3600

    def test_default_lifetime_is_the_shared_signup_link_expiry(self, jwt_svc):
        with _patch_jwt_service(jwt_svc):
            token = idp._create_signup_link_token(
                'invitee@example.com', credential_state='x'
            )
        claims = pyjwt.decode(token, options={'verify_signature': False})
        assert claims['exp'] - claims['iat'] == SIGNUP_LINK_EXPIRY_HOURS * 3600

    def test_missing_role_claim_defaults_to_member(self, jwt_svc):
        """Links minted before the ``role`` claim existed keep working."""
        with _patch_jwt_service(jwt_svc):
            token = jwt_svc.create_jws_token(
                {
                    'purpose': idp._SIGNUP_LINK_PURPOSE,
                    'email': 'invitee@example.com',
                },
                audience=JwtAudience.SIGNUP_LINK,
            )
            link = idp._verify_signup_link_token(token)
        assert link.role == 'member'

    def test_rejects_unrecognized_role(self, jwt_svc):
        with _patch_jwt_service(jwt_svc):
            token = jwt_svc.create_jws_token(
                {
                    'purpose': idp._SIGNUP_LINK_PURPOSE,
                    'email': 'invitee@example.com',
                    'role': 'not-a-real-role',
                },
                audience=JwtAudience.SIGNUP_LINK,
            )
            with pytest.raises(ValueError):
                idp._verify_signup_link_token(token)

    def test_rejects_token_with_malformed_org_id(self, jwt_svc):
        with _patch_jwt_service(jwt_svc):
            token = jwt_svc.create_jws_token(
                {
                    'purpose': idp._SIGNUP_LINK_PURPOSE,
                    'email': 'invitee@example.com',
                    'org_id': 'not-a-uuid',
                },
                audience=JwtAudience.SIGNUP_LINK,
            )
            with pytest.raises(ValueError):
                idp._verify_signup_link_token(token)

    def test_expires_after_configured_hours(self, jwt_svc):
        from datetime import datetime, timezone

        from freezegun import freeze_time

        start = datetime(2030, 1, 1, tzinfo=timezone.utc)
        with freeze_time(start) as frozen:
            with _patch_jwt_service(jwt_svc):
                token = _signup_token('invitee@example.com')

                frozen.move_to(
                    start + timedelta(hours=SIGNUP_LINK_EXPIRY_HOURS, seconds=1)
                )
                with pytest.raises(ValueError):
                    idp._verify_signup_link_token(token)

    def test_still_valid_just_before_expiry(self, jwt_svc):
        from datetime import datetime, timezone

        from freezegun import freeze_time

        start = datetime(2030, 1, 1, tzinfo=timezone.utc)
        with freeze_time(start) as frozen:
            with _patch_jwt_service(jwt_svc):
                token = _signup_token('invitee@example.com')

                frozen.move_to(
                    start + timedelta(hours=SIGNUP_LINK_EXPIRY_HOURS, seconds=-1)
                )
                link = idp._verify_signup_link_token(token)
        assert link.email == 'invitee@example.com'

    def test_rejects_token_with_wrong_purpose(self, jwt_svc):
        with _patch_jwt_service(jwt_svc):
            other_token = jwt_svc.create_jws_token(
                {'purpose': 'something_else', 'email': 'invitee@example.com'},
                audience=JwtAudience.SIGNUP_LINK,
            )
            with pytest.raises(ValueError):
                idp._verify_signup_link_token(other_token)

    def test_rejects_token_for_another_audience(self, jwt_svc):
        with _patch_jwt_service(jwt_svc):
            other_token = jwt_svc.create_jws_token(
                {'purpose': idp._SIGNUP_LINK_PURPOSE, 'email': 'invitee@example.com'},
                audience=JwtAudience.SESSION,
            )
            with pytest.raises(ValueError):
                idp._verify_signup_link_token(other_token)

    def test_rejects_token_without_an_audience(self, jwt_svc):
        key_id = jwt_svc.default_key_id
        secret = jwt_svc.get_key(key_id).key.get_secret_value()
        with _patch_jwt_service(jwt_svc):
            unscoped = pyjwt.encode(
                {'purpose': idp._SIGNUP_LINK_PURPOSE, 'email': 'invitee@example.com'},
                secret,
                algorithm='HS256',
                headers={'kid': key_id},
            )
            with pytest.raises(ValueError):
                idp._verify_signup_link_token(unscoped)

    def test_rejects_malformed_token(self, jwt_svc):
        with _patch_jwt_service(jwt_svc):
            with pytest.raises(ValueError):
                idp._verify_signup_link_token('not-a-jwt')

    def test_rejects_tampered_token(self, jwt_svc):
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com')
        # Flip a character in the middle of the signature rather than the
        # very last one: a trailing base64 group can be partially padded, so
        # flipping its last character sometimes leaves the decoded bytes (and
        # therefore the signature) unchanged -- a flaky false negative. A
        # middle character always sits in a complete 4-char/3-byte group, so
        # changing it is guaranteed to change the decoded signature bytes.
        header, body, signature = token.split('.')
        mid = len(signature) // 2
        flipped_char = 'a' if signature[mid] != 'a' else 'b'
        tampered_signature = signature[:mid] + flipped_char + signature[mid + 1 :]
        tampered = f'{header}.{body}.{tampered_signature}'
        with _patch_jwt_service(jwt_svc), pytest.raises(ValueError):
            idp._verify_signup_link_token(tampered)


# ── GET /oauth/idp/invite ────────────────────────────────────────────────


class TestCredentialState:
    def test_no_account(self):
        assert idp._credential_state(None) == idp._CREDENTIAL_STATE_NO_ACCOUNT

    def test_account_without_a_password(self):
        user = _mock_user(password_hash=None)
        assert idp._credential_state(user) == idp._CREDENTIAL_STATE_NO_PASSWORD

    def test_account_with_a_password_is_a_fingerprint_not_the_hash(self):
        user = _mock_user(password_hash='$argon2id$secret-hash')
        state = idp._credential_state(user)
        assert state not in (
            idp._CREDENTIAL_STATE_NO_ACCOUNT,
            idp._CREDENTIAL_STATE_NO_PASSWORD,
        )
        assert 'secret-hash' not in state

    def test_changes_when_the_password_changes(self):
        before = idp._credential_state(_mock_user(password_hash='hash-1'))
        after = idp._credential_state(_mock_user(password_hash='hash-2'))
        assert before != after

    def test_stable_for_the_same_password(self):
        assert idp._credential_state(
            _mock_user(password_hash='hash-1')
        ) == idp._credential_state(_mock_user(password_hash='hash-1'))

    def test_the_three_kinds_of_state_never_collide(self):
        states = {
            idp._credential_state(None),
            idp._credential_state(_mock_user(password_hash=None)),
            idp._credential_state(_mock_user(password_hash='new')),
            idp._credential_state(_mock_user(password_hash='nopw')),
        }
        assert len(states) == 4


class TestIdpInviteForm:
    def test_404_when_unavailable(self, client, jwt_svc):
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com')
        with patch(
            'server.routes.idp._get_integrated_idp_provider',
            new=AsyncMock(return_value=None),
        ):
            response = client.get(f'/oauth/{IDP_INVITE_PATH}', params={'token': token})
        assert response.status_code == 404

    def test_renders_form_with_valid_token(self, client, jwt_svc):
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com')
            with patch(
                'server.routes.idp._get_integrated_idp_provider',
                new=AsyncMock(return_value=_fake_integrated_idp_provider()),
            ):
                response = client.get(
                    f'/oauth/{IDP_INVITE_PATH}', params={'token': token}
                )
        assert response.status_code == 200
        assert 'invitee@example.com' in response.text
        assert 'name="token"' in response.text
        # The email is shown as plain text, not an editable form field --
        # it's sourced solely from the verified token (see
        # idp_invite_accept, which doesn't even accept an `email` field).
        assert 'name="email"' not in response.text
        assert '<p class="value-display">invitee@example.com</p>' in response.text

    def test_400_on_invalid_token(self, client):
        with patch(
            'server.routes.idp._get_integrated_idp_provider',
            new=AsyncMock(return_value=_fake_integrated_idp_provider()),
        ):
            response = client.get(
                f'/oauth/{IDP_INVITE_PATH}', params={'token': 'garbage'}
            )
        assert response.status_code == 400

    def test_escapes_email_in_rendered_html(self, client, jwt_svc):
        """Defense in depth: even though ``EmailStr`` validation on the
        minting endpoint should reject HTML-special characters, the email
        is still HTML-escaped before being rendered as page text."""
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com')
            with patch(
                'server.routes.idp._verify_signup_link_token',
                return_value=idp.SignupLinkPayload(
                    email='<script>alert(1)</script>@example.com',
                    org_id=None,
                    role='member',
                ),
            ):
                with patch(
                    'server.routes.idp._get_integrated_idp_provider',
                    new=AsyncMock(return_value=_fake_integrated_idp_provider()),
                ):
                    response = client.get(
                        f'/oauth/{IDP_INVITE_PATH}', params={'token': token}
                    )
        assert response.status_code == 200
        assert '<script>' not in response.text
        assert '&lt;script&gt;' in response.text

    def test_400_on_expired_token(self, client, jwt_svc):
        from datetime import datetime, timezone

        from freezegun import freeze_time

        start = datetime(2030, 1, 1, tzinfo=timezone.utc)
        with freeze_time(start) as frozen:
            with _patch_jwt_service(jwt_svc):
                token = _signup_token('invitee@example.com')

            frozen.move_to(start + timedelta(hours=SIGNUP_LINK_EXPIRY_HOURS, seconds=1))
            with patch(
                'server.routes.idp._get_integrated_idp_provider',
                new=AsyncMock(return_value=_fake_integrated_idp_provider()),
            ):
                response = client.get(
                    f'/oauth/{IDP_INVITE_PATH}', params={'token': token}
                )
        assert response.status_code == 400


# ── POST /oauth/idp/invite ───────────────────────────────────────────────


class TestIdpInviteFormReplay:
    @staticmethod
    def _get(client, token):
        return client.get(f'/oauth/{IDP_INVITE_PATH}', params={'token': token})

    def test_used_link_gets_no_form(self, client, jwt_svc):
        user = _mock_user(email='invitee@example.com', password_hash='changed')
        with _patch_jwt_service(jwt_svc):
            token = _signup_token(
                'invitee@example.com',
                credential_state=idp._CREDENTIAL_STATE_NO_PASSWORD,
            )
            with (
                _available(),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                    return_value=user,
                ),
            ):
                response = self._get(client, token)

        assert response.status_code == 400
        assert 'already been used' in response.json()['detail']

    def test_unused_link_gets_the_form(self, client, jwt_svc):
        user = _mock_user(email='invitee@example.com', password_hash='current')
        with _patch_jwt_service(jwt_svc):
            token = _signup_token(
                'invitee@example.com', credential_state=idp._credential_state(user)
            )
            with (
                _available(),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                    return_value=user,
                ),
            ):
                response = self._get(client, token)

        assert response.status_code == 200

    def test_link_without_a_credential_state_does_not_look_the_account_up(
        self, client, jwt_svc
    ):
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com')
            with (
                _available(),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                ) as get_user,
            ):
                response = self._get(client, token)

        assert response.status_code == 200
        get_user.assert_not_awaited()

    def test_invitation_link_keeps_its_form_when_the_account_exists(
        self, client, jwt_svc
    ):
        """``idp_invite_accept`` hands such a link to the regular sign-in."""
        user = _mock_user(email='invitee@example.com', password_hash='current')
        with _patch_jwt_service(jwt_svc):
            token = _signup_token(
                'invitee@example.com',
                invitation_token='inv-token-123',
                credential_state=idp._CREDENTIAL_STATE_NO_ACCOUNT,
            )
            with (
                _available(),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                    return_value=user,
                ),
            ):
                response = self._get(client, token)

        assert response.status_code == 200


class TestIdpInviteAccept:
    def test_404_when_unavailable(self, client, jwt_svc):
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com')
        with patch(
            'server.routes.idp._get_integrated_idp_provider',
            new=AsyncMock(return_value=None),
        ):
            response = client.post(
                f'/oauth/{IDP_INVITE_PATH}',
                data={
                    'token': token,
                    'password': 'password123',
                    'confirm_password': 'password123',
                },
            )
        assert response.status_code == 404

    def test_400_on_invalid_token(self, client):
        with patch(
            'server.routes.idp._get_integrated_idp_provider',
            new=AsyncMock(return_value=_fake_integrated_idp_provider()),
        ):
            response = client.post(
                f'/oauth/{IDP_INVITE_PATH}',
                data={
                    'token': 'garbage',
                    'password': 'password123',
                    'confirm_password': 'password123',
                },
            )
        assert response.status_code == 400

    def test_password_mismatch_redirects_with_error(self, client, jwt_svc):
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com')
            with patch(
                'server.routes.idp._get_integrated_idp_provider',
                new=AsyncMock(return_value=_fake_integrated_idp_provider()),
            ):
                response = client.post(
                    f'/oauth/{IDP_INVITE_PATH}',
                    data={
                        'token': token,
                        'password': 'password123',
                        'confirm_password': 'different123',
                    },
                    follow_redirects=False,
                )
        assert response.status_code == 302
        query = parse_qs(urlparse(response.headers['location']).query)
        assert query['error'] == ['password_mismatch']
        assert query['token'] == [token]

    def test_password_too_short_redirects_with_error(self, client, jwt_svc):
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com')
            with patch(
                'server.routes.idp._get_integrated_idp_provider',
                new=AsyncMock(return_value=_fake_integrated_idp_provider()),
            ):
                response = client.post(
                    f'/oauth/{IDP_INVITE_PATH}',
                    data={
                        'token': token,
                        'password': 'short',
                        'confirm_password': 'short',
                    },
                    follow_redirects=False,
                )
        assert response.status_code == 302
        query = parse_qs(urlparse(response.headers['location']).query)
        assert query['error'] == ['password_too_short']

    def test_resets_existing_password(self, client, jwt_svc):
        """A link for an email whose account already has a password resets
        it (and logs in as that user) rather than refusing -- this is the
        only password-reset mechanism this IDP has, and minting the link is
        itself the admin action that authorizes the reset."""
        existing = _mock_user(
            email='invitee@example.com', password_hash='existing_hash'
        )
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com')
            with (
                patch(
                    'server.routes.idp._get_integrated_idp_provider',
                    new=AsyncMock(return_value=_fake_integrated_idp_provider()),
                ),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                    return_value=existing,
                ),
                patch(
                    'server.routes.idp._set_password_hash_if_unchanged',
                    new_callable=AsyncMock,
                ) as mock_set_hash,
                patch(
                    'server.routes.idp.UserStore.create_user',
                    new_callable=AsyncMock,
                ) as mock_create,
                _patch_complete_login() as mock_complete,
            ):
                mock_complete.return_value = RedirectResponse('/', status_code=302)
                client.post(
                    f'/oauth/{IDP_INVITE_PATH}',
                    data={
                        'token': token,
                        'password': 'new-password123',
                        'confirm_password': 'new-password123',
                    },
                    follow_redirects=False,
                )

        mock_set_hash.assert_awaited_once()
        assert mock_set_hash.call_args.args[0] == str(existing.id)
        mock_create.assert_not_awaited()
        mock_complete.assert_awaited_once()
        assert mock_complete.call_args.kwargs['is_new_user'] is False
        assert mock_complete.call_args.kwargs['user'] is existing

    def test_a_reset_password_is_recorded_in_the_audit_log(self, client, jwt_svc):
        # Arrange
        existing = _mock_user(email='invitee@example.com', password_hash='old_hash')
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com')
            with (
                _available(),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                    return_value=existing,
                ),
                patch(
                    'server.routes.idp._set_password_hash_if_unchanged',
                    new_callable=AsyncMock,
                ),
                _patch_complete_login() as mock_complete,
            ):
                mock_complete.return_value = RedirectResponse('/', status_code=302)

                # Act
                client.post(
                    f'/oauth/{IDP_INVITE_PATH}',
                    data={
                        'token': token,
                        'password': 'new-password123',
                        'confirm_password': 'new-password123',
                    },
                    follow_redirects=False,
                )

        # Assert: the completed login records the password with the sign-in.
        assert mock_complete.call_args.kwargs['password_set'] is True

    def test_claims_existing_passwordless_account(self, client, jwt_svc):
        user_id = derive_idp_user_id('invitee@example.com')
        existing = _mock_user(
            user_id=user_id, email='invitee@example.com', password_hash=None
        )
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com')
            with (
                patch(
                    'server.routes.idp._get_integrated_idp_provider',
                    new=AsyncMock(return_value=_fake_integrated_idp_provider()),
                ),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                    return_value=existing,
                ),
                patch(
                    'server.routes.idp._set_password_hash_if_unchanged',
                    new_callable=AsyncMock,
                ) as mock_set_hash,
                patch(
                    'server.routes.idp.UserStore.create_user',
                    new_callable=AsyncMock,
                ) as mock_create,
                _patch_complete_login() as mock_complete,
            ):
                mock_complete.return_value = RedirectResponse('/', status_code=302)
                client.post(
                    f'/oauth/{IDP_INVITE_PATH}',
                    data={
                        'token': token,
                        'password': 'password123',
                        'confirm_password': 'password123',
                    },
                    follow_redirects=False,
                )

        mock_set_hash.assert_awaited_once()
        assert mock_set_hash.call_args.args[0] == str(existing.id)
        mock_create.assert_not_awaited()
        mock_complete.assert_awaited_once()
        assert mock_complete.call_args.kwargs['is_new_user'] is False
        assert mock_complete.call_args.kwargs['user'] is existing

    def test_creates_user_and_hashes_password(self, client, jwt_svc):
        user_id = derive_idp_user_id('invitee@example.com')
        mock_user = _mock_user(user_id=user_id, accepted_tos=None)
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com')
            with (
                patch(
                    'server.routes.idp._get_integrated_idp_provider',
                    new=AsyncMock(return_value=_fake_integrated_idp_provider()),
                ),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                    return_value=None,
                ),
                patch(
                    'server.routes.idp.UserStore.get_user_by_email',
                    new_callable=AsyncMock,
                    return_value=None,
                ),
                patch(
                    'server.routes.idp.UserStore.create_user',
                    new_callable=AsyncMock,
                    return_value=mock_user,
                ) as mock_create,
                patch(
                    'server.routes.idp._set_password_hash_if_unchanged',
                    new_callable=AsyncMock,
                ) as mock_set_hash,
                _patch_complete_login() as mock_complete,
            ):
                mock_complete.return_value = RedirectResponse('/', status_code=302)
                client.post(
                    f'/oauth/{IDP_INVITE_PATH}',
                    data={
                        'token': token,
                        'password': 'password123',
                        'confirm_password': 'password123',
                    },
                    follow_redirects=False,
                )

        mock_create.assert_awaited_once()
        assert mock_create.call_args.args[0] == user_id
        mock_set_hash.assert_awaited_once()
        mock_complete.assert_awaited_once()
        assert mock_complete.call_args.kwargs['is_new_user'] is True
        assert mock_complete.call_args.kwargs['user'] is mock_user
        # Does not grant the super-admin role -- ordinary invited user.
        assert mock_complete.call_args.kwargs['email'] == 'invitee@example.com'

    def test_a_new_account_from_a_sign_up_link_is_recorded(self, client, jwt_svc):
        # Arrange
        user = _mock_user(
            user_id=derive_idp_user_id('invitee@example.com'),
            email='invitee@example.com',
        )
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com')
            with (
                _available(),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                    return_value=None,
                ),
                patch(
                    'server.routes.idp.UserStore.get_user_by_email',
                    new_callable=AsyncMock,
                    return_value=None,
                ),
                patch(
                    'server.routes.idp.UserStore.create_user',
                    new_callable=AsyncMock,
                    return_value=user,
                ),
                patch(
                    'server.routes.idp._set_password_hash_if_unchanged',
                    new_callable=AsyncMock,
                ),
                _patch_audit_log() as mock_record,
                _patch_complete_login() as mock_complete,
            ):
                mock_complete.return_value = RedirectResponse('/', status_code=302)

                # Act
                _post_invite(client, token)

        # Assert: the invited person is the actor of their own event.
        assert _recorded_actions(mock_record) == ['user.created']
        recorded = mock_record.await_args.kwargs
        assert recorded['signing_in'] is user
        assert (recorded['target_id'], recorded['target_name']) == (
            str(user.id),
            'invitee@example.com',
        )

    def test_replay_is_refused_and_does_not_reset_the_password(self, client, jwt_svc):
        """Use the same token twice: the first POST creates the account and
        sets its password; the second is refused and changes nothing."""
        created_user = _mock_user(
            user_id=derive_idp_user_id('invitee@example.com'),
            email='invitee@example.com',
            password_hash=None,
        )
        account_exists = False

        async def fake_get_user_by_id(_user_id):
            return created_user if account_exists else None

        async def fake_create_user(*_args, **_kwargs):
            nonlocal account_exists
            account_exists = True
            return created_user

        async def fake_set_if_unchanged(_user_id, hashed, expected):
            if created_user.password_hash != expected:
                return False
            created_user.password_hash = hashed
            return True

        with _patch_jwt_service(jwt_svc):
            token = _signup_token(
                'invitee@example.com',
                credential_state=idp._CREDENTIAL_STATE_NO_ACCOUNT,
            )
            with (
                _available(),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    side_effect=fake_get_user_by_id,
                ),
                patch(
                    'server.routes.idp.UserStore.get_user_by_email',
                    new_callable=AsyncMock,
                    return_value=None,
                ),
                patch(
                    'server.routes.idp.UserStore.create_user',
                    side_effect=fake_create_user,
                ) as mock_create,
                patch(
                    'server.routes.idp._set_password_hash_if_unchanged',
                    side_effect=fake_set_if_unchanged,
                ),
                _patch_complete_login() as mock_complete,
            ):
                mock_complete.return_value = RedirectResponse('/', status_code=302)
                first = _post_invite(client, token, 'password123')
                second = _post_invite(client, token, 'different456')

        assert first.status_code == 302
        assert parse_qs(urlparse(second.headers['location']).query)['error'] == [
            'link_used'
        ]
        mock_create.assert_awaited_once()
        mock_complete.assert_awaited_once()
        assert verify_password('password123', created_user.password_hash)
        assert not verify_password('different456', created_user.password_hash)

    @staticmethod
    @contextmanager
    def _existing_account(user, *, set_hash):
        """An account that exists, with the CAS password write stubbed."""
        with (
            _available(),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=user,
            ),
            patch(
                'server.routes.idp._set_password_hash_if_unchanged',
                new=set_hash,
            ),
            patch(
                'server.routes.idp.UserStore.create_user',
                new_callable=AsyncMock,
            ) as mock_create,
            _patch_complete_login() as mock_complete,
        ):
            mock_complete.return_value = RedirectResponse('/', status_code=302)
            yield mock_complete, mock_create

    @staticmethod
    def _error_of(response) -> list[str]:
        return parse_qs(urlparse(response.headers['location']).query)['error']

    def test_reset_link_works_once(self, client, jwt_svc):
        """A link minted for an account with a password resets it, and the
        same link is refused afterwards."""
        user = _mock_user(email='invitee@example.com', password_hash='old-hash')

        async def set_hash(_user_id, hashed, expected):
            if user.password_hash != expected:
                return False
            user.password_hash = hashed
            return True

        set_hash_mock = AsyncMock(side_effect=set_hash)
        with _patch_jwt_service(jwt_svc):
            token = _signup_token(
                'invitee@example.com', credential_state=idp._credential_state(user)
            )
            with self._existing_account(user, set_hash=set_hash_mock) as (complete, _):
                first = _post_invite(client, token, 'password123')
                second = _post_invite(client, token, 'different456')

        assert first.status_code == 302
        assert self._error_of(second) == ['link_used']
        assert set_hash_mock.await_count == 1
        complete.assert_awaited_once()
        assert verify_password('password123', user.password_hash)

    def test_reset_link_is_dead_once_another_link_reset_the_password(
        self, client, jwt_svc
    ):
        """Two links were minted for one account; using one kills the other."""
        user = _mock_user(email='invitee@example.com', password_hash='old-hash')
        set_hash = AsyncMock(return_value=True)
        with _patch_jwt_service(jwt_svc):
            token = _signup_token(
                'invitee@example.com', credential_state=idp._credential_state(user)
            )
            user.password_hash = 'changed-by-the-other-link'
            with self._existing_account(user, set_hash=set_hash) as (complete, _):
                response = _post_invite(client, token)

        assert self._error_of(response) == ['link_used']
        set_hash.assert_not_awaited()
        complete.assert_not_awaited()

    def test_signup_link_is_refused_once_the_account_exists(self, client, jwt_svc):
        """A link minted for a new email must not reset the password of the
        account that email got in the meantime."""
        user = _mock_user(email='invitee@example.com', password_hash='their-hash')
        set_hash = AsyncMock(return_value=True)
        with _patch_jwt_service(jwt_svc):
            token = _signup_token(
                'invitee@example.com',
                credential_state=idp._CREDENTIAL_STATE_NO_ACCOUNT,
            )
            with self._existing_account(user, set_hash=set_hash) as (complete, _):
                response = _post_invite(client, token)

        assert self._error_of(response) == ['link_used']
        set_hash.assert_not_awaited()
        complete.assert_not_awaited()

    def test_reset_link_is_refused_once_the_account_is_deleted(self, client, jwt_svc):
        """A reset link must not recreate an account that was deleted."""
        user = _mock_user(email='invitee@example.com', password_hash='old-hash')
        set_hash = AsyncMock(return_value=True)
        with _patch_jwt_service(jwt_svc):
            token = _signup_token(
                'invitee@example.com', credential_state=idp._credential_state(user)
            )
            with (
                self._existing_account(None, set_hash=set_hash) as (complete, create),
                patch(
                    'server.routes.idp.UserStore.get_user_by_email',
                    new_callable=AsyncMock,
                    return_value=None,
                ),
            ):
                response = _post_invite(client, token)

        assert self._error_of(response) == ['link_used']
        create.assert_not_awaited()
        set_hash.assert_not_awaited()
        complete.assert_not_awaited()

    def test_claim_link_for_a_passwordless_account_works_once(self, client, jwt_svc):
        user = _mock_user(email='invitee@example.com', password_hash=None)

        async def set_hash(_user_id, hashed, expected):
            if user.password_hash != expected:
                return False
            user.password_hash = hashed
            return True

        with _patch_jwt_service(jwt_svc):
            token = _signup_token(
                'invitee@example.com',
                credential_state=idp._CREDENTIAL_STATE_NO_PASSWORD,
            )
            with self._existing_account(
                user, set_hash=AsyncMock(side_effect=set_hash)
            ) as (
                complete,
                _,
            ):
                first = _post_invite(client, token, 'password123')
                second = _post_invite(client, token, 'different456')

        assert first.status_code == 302
        assert self._error_of(second) == ['link_used']
        complete.assert_awaited_once()

    def test_losing_the_race_to_another_use_of_the_link_changes_nothing(
        self, client, jwt_svc
    ):
        """Both requests read the old state, so only the compare-and-swap
        stops the second one; it must not log the user in."""
        user = _mock_user(email='invitee@example.com', password_hash='old-hash')
        with _patch_jwt_service(jwt_svc):
            token = _signup_token(
                'invitee@example.com', credential_state=idp._credential_state(user)
            )
            with self._existing_account(
                user, set_hash=AsyncMock(return_value=False)
            ) as (complete, _):
                response = _post_invite(client, token)

        assert self._error_of(response) == ['link_used']
        complete.assert_not_awaited()

    def test_losing_the_race_when_creating_the_account(self, client, jwt_svc):
        user = _mock_user(email='invitee@example.com', password_hash=None)
        with _patch_jwt_service(jwt_svc):
            token = _signup_token(
                'invitee@example.com',
                credential_state=idp._CREDENTIAL_STATE_NO_ACCOUNT,
            )
            with (
                _available(),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                    return_value=None,
                ),
                patch(
                    'server.routes.idp.UserStore.get_user_by_email',
                    new_callable=AsyncMock,
                    return_value=None,
                ),
                patch(
                    'server.routes.idp.UserStore.create_user',
                    new_callable=AsyncMock,
                    return_value=user,
                ),
                patch(
                    'server.routes.idp._set_password_hash_if_unchanged',
                    new=AsyncMock(return_value=False),
                ),
                _patch_complete_login() as complete,
            ):
                response = _post_invite(client, token)

        assert self._error_of(response) == ['link_used']
        complete.assert_not_awaited()

    def test_a_rejected_form_does_not_use_up_the_link(self, client, jwt_svc):
        """A mismatched or too-short password re-renders the form; the link
        stays usable for the next attempt."""
        user = _mock_user(email='invitee@example.com', password_hash='old-hash')
        set_hash = AsyncMock(return_value=True)
        with _patch_jwt_service(jwt_svc):
            token = _signup_token(
                'invitee@example.com', credential_state=idp._credential_state(user)
            )
            with self._existing_account(user, set_hash=set_hash) as (complete, _):
                too_short = _post_invite(client, token, 'short')
                good = _post_invite(client, token, 'password123')

        assert self._error_of(too_short) == ['password_too_short']
        assert good.status_code == 302
        set_hash.assert_awaited_once()
        complete.assert_awaited_once()

    def test_link_without_a_credential_state_is_not_checked(self, client, jwt_svc):
        """Links minted before replay protection keep working, as before."""
        user = _mock_user(email='invitee@example.com', password_hash='old-hash')
        set_hash = AsyncMock(return_value=True)
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com')
            with self._existing_account(user, set_hash=set_hash) as (complete, _):
                response = _post_invite(client, token)

        assert response.status_code == 302
        set_hash.assert_awaited_once()
        complete.assert_awaited_once()

    def test_existing_hash_is_what_the_password_write_must_still_find(
        self, client, jwt_svc
    ):
        """The write is conditional on the hash the link was checked against."""
        user = _mock_user(email='invitee@example.com', password_hash='old-hash')
        set_hash = AsyncMock(return_value=True)
        with _patch_jwt_service(jwt_svc):
            token = _signup_token(
                'invitee@example.com', credential_state=idp._credential_state(user)
            )
            with self._existing_account(user, set_hash=set_hash):
                _post_invite(client, token)

        assert set_hash.call_args.args[0] == str(user.id)
        assert set_hash.call_args.args[2] == 'old-hash'

    def test_ignores_client_supplied_email_field(self, client, jwt_svc):
        """The route doesn't even declare an ``email`` Form field, so a
        client cannot override the email embedded in the token -- the
        account is always created/claimed for the token's email."""
        user_id = derive_idp_user_id('invitee@example.com')
        mock_user = _mock_user(user_id=user_id, accepted_tos=None)
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com')
            with (
                patch(
                    'server.routes.idp._get_integrated_idp_provider',
                    new=AsyncMock(return_value=_fake_integrated_idp_provider()),
                ),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                    return_value=None,
                ),
                patch(
                    'server.routes.idp.UserStore.get_user_by_email',
                    new_callable=AsyncMock,
                    return_value=None,
                ),
                patch(
                    'server.routes.idp.UserStore.create_user',
                    new_callable=AsyncMock,
                    return_value=mock_user,
                ) as mock_create,
                patch(
                    'server.routes.idp._set_password_hash_if_unchanged',
                    new_callable=AsyncMock,
                ),
                _patch_complete_login() as mock_complete,
            ):
                mock_complete.return_value = RedirectResponse('/', status_code=302)
                client.post(
                    f'/oauth/{IDP_INVITE_PATH}',
                    data={
                        'token': token,
                        'password': 'password123',
                        'confirm_password': 'password123',
                        'email': 'attacker@evil.com',
                    },
                    follow_redirects=False,
                )

        mock_create.assert_awaited_once()
        assert mock_create.call_args.args[0] == user_id
        assert mock_complete.call_args.kwargs['email'] == 'invitee@example.com'

    def test_create_user_failure_returns_500(self, client, jwt_svc):
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com')
            with (
                patch(
                    'server.routes.idp._get_integrated_idp_provider',
                    new=AsyncMock(return_value=_fake_integrated_idp_provider()),
                ),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                    return_value=None,
                ),
                patch(
                    'server.routes.idp.UserStore.get_user_by_email',
                    new_callable=AsyncMock,
                    return_value=None,
                ),
                patch(
                    'server.routes.idp.UserStore.create_user',
                    new_callable=AsyncMock,
                    return_value=None,
                ),
            ):
                response = client.post(
                    f'/oauth/{IDP_INVITE_PATH}',
                    data={
                        'token': token,
                        'password': 'password123',
                        'confirm_password': 'password123',
                    },
                )
        assert response.status_code == 500


# ── org membership via admin-issued link (org_id claim) ─────────────────


class TestIdpInviteAcceptOrgMembership:
    def test_adds_user_to_org_when_not_already_a_member(self, client, jwt_svc):
        org_id = uuid.uuid4()
        user_id = derive_idp_user_id('invitee@example.com')
        existing = _mock_user(
            user_id=user_id, email='invitee@example.com', password_hash=None
        )
        mock_role = MagicMock(id=7)
        mock_settings = MagicMock()
        mock_settings.agent_settings.llm.api_key.get_secret_value.return_value = (
            'sk-test'
        )

        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com', org_id=org_id)
            with (
                patch(
                    'server.routes.idp._get_integrated_idp_provider',
                    new=AsyncMock(return_value=_fake_integrated_idp_provider()),
                ),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                    return_value=existing,
                ),
                patch(
                    'server.routes.idp._set_password_hash_if_unchanged',
                    new_callable=AsyncMock,
                ),
                patch(
                    'server.routes.idp.OrgMemberStore.get_org_member',
                    new_callable=AsyncMock,
                    return_value=None,
                ),
                patch(
                    'server.routes.idp.OrgStore.get_org_by_id',
                    new_callable=AsyncMock,
                    return_value=MagicMock(),
                ),
                patch(
                    'server.routes.idp.RoleStore.get_role_by_name',
                    new_callable=AsyncMock,
                    return_value=mock_role,
                ),
                patch(
                    'server.routes.idp.OrgService.create_litellm_integration',
                    new_callable=AsyncMock,
                    return_value=mock_settings,
                ),
                patch(
                    'server.routes.idp.OrgMemberStore.add_user_to_org',
                    new_callable=AsyncMock,
                ) as mock_add,
                _patch_complete_login() as mock_complete,
            ):
                mock_complete.return_value = RedirectResponse('/', status_code=302)
                client.post(
                    f'/oauth/{IDP_INVITE_PATH}',
                    data={
                        'token': token,
                        'password': 'password123',
                        'confirm_password': 'password123',
                    },
                    follow_redirects=False,
                )

        mock_add.assert_awaited_once()
        kwargs = mock_add.call_args.kwargs
        assert kwargs['org_id'] == org_id
        assert kwargs['user_id'] == existing.id
        assert kwargs['role_id'] == mock_role.id
        assert kwargs['llm_api_key'] == 'sk-test'
        assert kwargs['status'] == 'active'

    def test_skips_when_already_a_member(self, client, jwt_svc):
        """No change if the user is already in the org -- matches the
        feature's stated contract, and avoids ``add_user_to_org`` raising
        on the duplicate (org_id, user_id) primary key."""
        org_id = uuid.uuid4()
        user_id = derive_idp_user_id('invitee@example.com')
        existing = _mock_user(
            user_id=user_id, email='invitee@example.com', password_hash=None
        )

        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com', org_id=org_id)
            with (
                patch(
                    'server.routes.idp._get_integrated_idp_provider',
                    new=AsyncMock(return_value=_fake_integrated_idp_provider()),
                ),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                    return_value=existing,
                ),
                patch(
                    'server.routes.idp._set_password_hash_if_unchanged',
                    new_callable=AsyncMock,
                ),
                patch(
                    'server.routes.idp.OrgMemberStore.get_org_member',
                    new_callable=AsyncMock,
                    return_value=MagicMock(),
                ),
                patch(
                    'server.routes.idp.OrgStore.get_org_by_id',
                    new_callable=AsyncMock,
                ) as mock_get_org,
                patch(
                    'server.routes.idp.OrgMemberStore.add_user_to_org',
                    new_callable=AsyncMock,
                ) as mock_add,
                _patch_complete_login() as mock_complete,
            ):
                mock_complete.return_value = RedirectResponse('/', status_code=302)
                client.post(
                    f'/oauth/{IDP_INVITE_PATH}',
                    data={
                        'token': token,
                        'password': 'password123',
                        'confirm_password': 'password123',
                    },
                    follow_redirects=False,
                )

        mock_add.assert_not_awaited()
        # Doesn't even bother looking up the org once membership is confirmed.
        mock_get_org.assert_not_awaited()

    def test_no_org_lookup_when_token_has_no_org_id(self, client, jwt_svc):
        user_id = derive_idp_user_id('invitee@example.com')
        existing = _mock_user(
            user_id=user_id, email='invitee@example.com', password_hash=None
        )

        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com')
            with (
                patch(
                    'server.routes.idp._get_integrated_idp_provider',
                    new=AsyncMock(return_value=_fake_integrated_idp_provider()),
                ),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                    return_value=existing,
                ),
                patch(
                    'server.routes.idp._set_password_hash_if_unchanged',
                    new_callable=AsyncMock,
                ),
                patch(
                    'server.routes.idp.OrgMemberStore.get_org_member',
                    new_callable=AsyncMock,
                ) as mock_get_member,
                patch(
                    'server.routes.idp.OrgMemberStore.add_user_to_org',
                    new_callable=AsyncMock,
                ) as mock_add,
                _patch_complete_login() as mock_complete,
            ):
                mock_complete.return_value = RedirectResponse('/', status_code=302)
                client.post(
                    f'/oauth/{IDP_INVITE_PATH}',
                    data={
                        'token': token,
                        'password': 'password123',
                        'confirm_password': 'password123',
                    },
                    follow_redirects=False,
                )

        mock_get_member.assert_not_awaited()
        mock_add.assert_not_awaited()

    def test_org_not_found_does_not_block_login(self, client, jwt_svc):
        """If the org named in the token no longer exists by the time the
        link is used, the password is still set and the user still logs
        in -- adding them to a dangling org is simply skipped."""
        org_id = uuid.uuid4()
        user_id = derive_idp_user_id('invitee@example.com')
        existing = _mock_user(
            user_id=user_id, email='invitee@example.com', password_hash=None
        )

        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com', org_id=org_id)
            with (
                patch(
                    'server.routes.idp._get_integrated_idp_provider',
                    new=AsyncMock(return_value=_fake_integrated_idp_provider()),
                ),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                    return_value=existing,
                ),
                patch(
                    'server.routes.idp._set_password_hash_if_unchanged',
                    new_callable=AsyncMock,
                ),
                patch(
                    'server.routes.idp.OrgMemberStore.get_org_member',
                    new_callable=AsyncMock,
                    return_value=None,
                ),
                patch(
                    'server.routes.idp.OrgStore.get_org_by_id',
                    new_callable=AsyncMock,
                    return_value=None,
                ),
                patch(
                    'server.routes.idp.OrgMemberStore.add_user_to_org',
                    new_callable=AsyncMock,
                ) as mock_add,
                _patch_complete_login() as mock_complete,
            ):
                mock_complete.return_value = RedirectResponse('/', status_code=302)
                response = client.post(
                    f'/oauth/{IDP_INVITE_PATH}',
                    data={
                        'token': token,
                        'password': 'password123',
                        'confirm_password': 'password123',
                    },
                    follow_redirects=False,
                )

        mock_add.assert_not_awaited()
        mock_complete.assert_awaited_once()
        assert response.status_code == 302

    def test_litellm_integration_failure_does_not_block_login(self, client, jwt_svc):
        """A failure while provisioning org access is logged and swallowed
        rather than failing the whole request -- the password was already
        set and the user should still be able to log in."""
        org_id = uuid.uuid4()
        user_id = derive_idp_user_id('invitee@example.com')
        existing = _mock_user(
            user_id=user_id, email='invitee@example.com', password_hash=None
        )
        mock_role = MagicMock(id=7)

        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com', org_id=org_id)
            with (
                patch(
                    'server.routes.idp._get_integrated_idp_provider',
                    new=AsyncMock(return_value=_fake_integrated_idp_provider()),
                ),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                    return_value=existing,
                ),
                patch(
                    'server.routes.idp._set_password_hash_if_unchanged',
                    new_callable=AsyncMock,
                ),
                patch(
                    'server.routes.idp.OrgMemberStore.get_org_member',
                    new_callable=AsyncMock,
                    return_value=None,
                ),
                patch(
                    'server.routes.idp.OrgStore.get_org_by_id',
                    new_callable=AsyncMock,
                    return_value=MagicMock(),
                ),
                patch(
                    'server.routes.idp.RoleStore.get_role_by_name',
                    new_callable=AsyncMock,
                    return_value=mock_role,
                ),
                patch(
                    'server.routes.idp.OrgService.create_litellm_integration',
                    new_callable=AsyncMock,
                    side_effect=RuntimeError('litellm down'),
                ),
                patch(
                    'server.routes.idp.OrgMemberStore.add_user_to_org',
                    new_callable=AsyncMock,
                ) as mock_add,
                _patch_complete_login() as mock_complete,
            ):
                mock_complete.return_value = RedirectResponse('/', status_code=302)
                response = client.post(
                    f'/oauth/{IDP_INVITE_PATH}',
                    data={
                        'token': token,
                        'password': 'password123',
                        'confirm_password': 'password123',
                    },
                    follow_redirects=False,
                )

        mock_add.assert_not_awaited()
        mock_complete.assert_awaited_once()
        assert response.status_code == 302


# ── POST /api/idp/signup-links (admin minting endpoint) ─────────────────


class TestCreateSignupLink:
    @pytest.fixture(autouse=True)
    def _no_existing_user(self):
        with (
            patch(
                'server.routes.idp.UserStore.get_user_by_email',
                new=AsyncMock(return_value=None),
            ),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new=AsyncMock(return_value=None),
            ),
        ):
            yield

    def test_404_when_idp_disabled(self, app, client):
        with (
            patch(
                'server.routes.idp._get_integrated_idp_provider',
                new=AsyncMock(return_value=None),
            ),
            _authenticated_as(app, 'admin-1'),
            _superadmin(),
        ):
            response = client.post(
                '/api/idp/signup-links', json={'email': 'invitee@example.com'}
            )
        assert response.status_code == 404

    def test_401_when_not_authenticated(self, app, client):
        with _available(), _authenticated_as(app, None):
            response = client.post(
                '/api/idp/signup-links', json={'email': 'invitee@example.com'}
            )
        assert response.status_code == 401

    def test_403_when_not_super_admin(self, app, client):
        with (
            _available(),
            _authenticated_as(app, 'user-1'),
            patch(
                'server.auth.authorization.get_user_org_role',
                AsyncMock(return_value=None),
            ),
            patch(
                'server.auth.authorization.get_user_super_role',
                AsyncMock(return_value=None),
            ),
        ):
            response = client.post(
                '/api/idp/signup-links', json={'email': 'invitee@example.com'}
            )
        assert response.status_code == 403

    def test_mints_link_for_super_admin(self, app, client, jwt_svc):
        with (
            _available(),
            _authenticated_as(app, 'admin-1'),
            _superadmin(),
            _patch_jwt_service(jwt_svc),
        ):
            response = client.post(
                '/api/idp/signup-links', json={'email': 'Invitee@Example.COM'}
            )
        assert response.status_code == 201
        body = response.json()
        assert IDP_INVITE_PATH in body['url']
        assert 'token=' in body['url']
        assert 'expires_at' in body

        # The minted token embeds the lower-cased email and is itself
        # verifiable by the accept endpoint's helper.
        query = parse_qs(urlparse(body['url']).query)
        token = query['token'][0]
        with _patch_jwt_service(jwt_svc):
            link = idp._verify_signup_link_token(token)
        assert link.email == 'invitee@example.com'
        assert link.org_id is None

    def test_a_minted_link_is_recorded_without_its_token(self, app, client, jwt_svc):
        # Arrange
        org_id = uuid.uuid4()
        with (
            _available(),
            _authenticated_as(app, 'admin-1'),
            _superadmin(),
            _patch_jwt_service(jwt_svc),
            patch(
                'server.routes.idp.OrgStore.get_org_by_id',
                new_callable=AsyncMock,
                return_value=MagicMock(),
            ),
            _patch_audit_log() as mock_record,
        ):
            # Act
            response = client.post(
                '/api/idp/signup-links',
                json={
                    'email': 'Invitee@Example.COM',
                    'org_id': str(org_id),
                    'role': 'admin',
                },
            )

        # Assert: recorded in the link's org, with the role and the expiry.
        body = response.json()
        recorded = mock_record.await_args.kwargs
        assert (recorded['action'], recorded['user_id'], recorded['org_id']) == (
            'user.signup_link.created',
            'admin-1',
            org_id,
        )
        assert recorded['target_name'] == 'invitee@example.com'
        role, expires_at = recorded['changes']
        assert role == {'field': 'role', 'old': None, 'new': 'admin'}
        assert expires_at['field'] == 'expires_at'
        assert datetime.fromisoformat(expires_at['new']) == datetime.fromisoformat(
            body['expires_at']
        )
        # The link is a credential.
        token = parse_qs(urlparse(body['url']).query)['token'][0]
        assert token not in str(mock_record.await_args)

    def test_mints_link_with_org_id(self, app, client, jwt_svc):
        org_id = uuid.uuid4()
        with (
            _available(),
            _authenticated_as(app, 'admin-1'),
            _superadmin(),
            _patch_jwt_service(jwt_svc),
            patch(
                'server.routes.idp.OrgStore.get_org_by_id',
                new_callable=AsyncMock,
                return_value=MagicMock(),
            ),
        ):
            response = client.post(
                '/api/idp/signup-links',
                json={'email': 'invitee@example.com', 'org_id': str(org_id)},
            )
        assert response.status_code == 201
        body = response.json()
        query = parse_qs(urlparse(body['url']).query)
        token = query['token'][0]
        with _patch_jwt_service(jwt_svc):
            link = idp._verify_signup_link_token(token)
        assert link.org_id == org_id

    @staticmethod
    def _minted_state(client, app, jwt_svc, email, *, by_id_user=None):
        with (
            _available(),
            _authenticated_as(app, 'admin-1'),
            _superadmin(),
            _patch_jwt_service(jwt_svc),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new=AsyncMock(return_value=by_id_user),
            ),
            patch(
                'server.routes.idp.check_can_add_user', new=AsyncMock(return_value=None)
            ),
        ):
            response = client.post('/api/idp/signup-links', json={'email': email})
            assert response.status_code == 201
            token = parse_qs(urlparse(response.json()['url']).query)['token'][0]
            return idp._verify_signup_link_token(token).credential_state

    def test_link_for_a_new_email_records_that_there_is_no_account(
        self, app, client, jwt_svc
    ):
        state = self._minted_state(client, app, jwt_svc, 'new@example.com')
        assert state == idp._CREDENTIAL_STATE_NO_ACCOUNT

    def test_link_for_an_account_records_its_password_state(self, app, client, jwt_svc):
        user = _mock_user(email='kept@example.com', password_hash='current-hash')
        state = self._minted_state(
            client, app, jwt_svc, 'kept@example.com', by_id_user=user
        )
        assert state == idp._credential_state(user)

    def test_link_for_a_passwordless_account_records_that(self, app, client, jwt_svc):
        user = _mock_user(email='kept@example.com', password_hash=None)
        state = self._minted_state(
            client, app, jwt_svc, 'kept@example.com', by_id_user=user
        )
        assert state == idp._CREDENTIAL_STATE_NO_PASSWORD

    def test_response_expiry_matches_the_token_expiry(self, app, client, jwt_svc):
        with (
            _available(),
            _authenticated_as(app, 'admin-1'),
            _superadmin(),
            _patch_jwt_service(jwt_svc),
        ):
            body = client.post(
                '/api/idp/signup-links', json={'email': 'new@example.com'}
            ).json()
        token = parse_qs(urlparse(body['url']).query)['token'][0]
        claims = pyjwt.decode(token, options={'verify_signature': False})
        reported = datetime.fromisoformat(body['expires_at'])
        assert abs(reported.timestamp() - claims['exp']) < 5

    @pytest.mark.asyncio
    async def test_records_an_invitation_for_the_setup_guide(
        self, app, jwt_svc, async_session_maker
    ):
        """Minting a link for a new address stamps ``instance_settings``, which
        the setup guide's "Invite users" step reads. A link for an address
        that already has an account is a password reset and leaves it alone.
        """
        async with async_session_maker() as session:
            session.add(InstanceSettings(id=1))
            await session.commit()

        async def mint(existing_user):
            with (
                _available(),
                _authenticated_as(app, 'admin-1'),
                _superadmin(),
                _patch_jwt_service(jwt_svc),
                patch('storage.database.a_session_maker', async_session_maker),
                patch(
                    'server.routes.idp.UserStore.get_user_by_email',
                    new_callable=AsyncMock,
                    return_value=existing_user,
                ),
            ):
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url='http://testserver'
                ) as client:
                    return await client.post(
                        '/api/idp/signup-links', json={'email': 'invitee@example.com'}
                    )

        async def minted_at():
            async with async_session_maker() as session:
                settings = await session.get(InstanceSettings, 1)
                return settings.signup_link_minted_at

        # Act + Assert: an existing account means a password reset.
        assert (await mint(_mock_user())).status_code == 201
        assert await minted_at() is None

        # Act + Assert: a new address means an invitation.
        assert (await mint(None)).status_code == 201
        assert await minted_at() is not None

    def test_404_when_org_id_not_found(self, app, client, jwt_svc):
        with (
            _available(),
            _authenticated_as(app, 'admin-1'),
            _superadmin(),
            _patch_jwt_service(jwt_svc),
            patch(
                'server.routes.idp.OrgStore.get_org_by_id',
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            response = client.post(
                '/api/idp/signup-links',
                json={
                    'email': 'invitee@example.com',
                    'org_id': str(uuid.uuid4()),
                },
            )
        assert response.status_code == 404

    def test_mints_superadmin_link_with_no_org_id(self, app, client, jwt_svc):
        with (
            _available(),
            _authenticated_as(app, 'admin-1'),
            _superadmin(),
            _patch_jwt_service(jwt_svc),
        ):
            response = client.post(
                '/api/idp/signup-links',
                json={'email': 'invitee@example.com', 'role': 'superadmin'},
            )
        assert response.status_code == 201
        body = response.json()
        assert body['role'] == 'superadmin'
        query = parse_qs(urlparse(body['url']).query)
        token = query['token'][0]
        with _patch_jwt_service(jwt_svc):
            link = idp._verify_signup_link_token(token)
        assert link.role == 'superadmin'
        assert link.org_id is None

    def test_400_when_superadmin_role_combined_with_org_id(self, app, client, jwt_svc):
        with (
            _available(),
            _authenticated_as(app, 'admin-1'),
            _superadmin(),
            _patch_jwt_service(jwt_svc),
        ):
            response = client.post(
                '/api/idp/signup-links',
                json={
                    'email': 'invitee@example.com',
                    'role': 'superadmin',
                    'org_id': str(uuid.uuid4()),
                },
            )
        assert response.status_code == 400

    def test_400_when_admin_role_missing_org_id(self, app, client, jwt_svc):
        with (
            _available(),
            _authenticated_as(app, 'admin-1'),
            _superadmin(),
            _patch_jwt_service(jwt_svc),
        ):
            response = client.post(
                '/api/idp/signup-links',
                json={'email': 'invitee@example.com', 'role': 'admin'},
            )
        assert response.status_code == 400

    def test_422_when_role_unrecognized(self, app, client, jwt_svc):
        with (
            _available(),
            _authenticated_as(app, 'admin-1'),
            _superadmin(),
            _patch_jwt_service(jwt_svc),
        ):
            response = client.post(
                '/api/idp/signup-links',
                json={'email': 'invitee@example.com', 'role': 'not-a-role'},
            )
        assert response.status_code == 422

    def test_mints_org_scoped_link_with_admin_role(self, app, client, jwt_svc):
        org_id = uuid.uuid4()
        with (
            _available(),
            _authenticated_as(app, 'admin-1'),
            _superadmin(),
            _patch_jwt_service(jwt_svc),
            patch(
                'server.routes.idp.OrgStore.get_org_by_id',
                new_callable=AsyncMock,
                return_value=MagicMock(),
            ),
        ):
            response = client.post(
                '/api/idp/signup-links',
                json={
                    'email': 'invitee@example.com',
                    'org_id': str(org_id),
                    'role': 'admin',
                },
            )
        assert response.status_code == 201
        body = response.json()
        assert body['role'] == 'admin'
        query = parse_qs(urlparse(body['url']).query)
        token = query['token'][0]
        with _patch_jwt_service(jwt_svc):
            link = idp._verify_signup_link_token(token)
        assert link.role == 'admin'
        assert link.org_id == org_id


# ── POST /oauth/idp/invite — role-driven acceptance (OHE-3510 follow-up) ──


class TestInviteAcceptRole:
    @pytest.mark.parametrize('field', ['is_disabled', 'deletion_pending'])
    def test_inactive_invitee_has_no_side_effects(self, client, jwt_svc, field):
        existing = _mock_user(email='invitee@example.com')
        setattr(existing, field, True)
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com', role='superadmin')
            with (
                _available(),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    AsyncMock(return_value=existing),
                ),
                patch(
                    'server.routes.idp._set_password_hash_if_unchanged', AsyncMock()
                ) as set_password,
                patch(
                    'server.routes.idp.UserStore.grant_super_admin', AsyncMock()
                ) as grant,
                patch(
                    'server.routes.idp._ensure_org_membership', AsyncMock()
                ) as membership,
                _patch_complete_login() as complete,
            ):
                response = client.post(
                    f'/oauth/{IDP_INVITE_PATH}',
                    data={
                        'token': token,
                        'password': 'password123',
                        'confirm_password': 'password123',
                    },
                    follow_redirects=False,
                )
        assert response.status_code == 302
        assert response.headers['location'].endswith('/login?account_disabled=true')
        for operation in (set_password, grant, membership, complete):
            operation.assert_not_awaited()

    def test_superadmin_role_grants_super_admin_instead_of_org_add(
        self, client, jwt_svc
    ):
        user_id = derive_idp_user_id('invitee@example.com')
        existing = _mock_user(
            user_id=user_id, email='invitee@example.com', password_hash=None
        )

        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com', role='superadmin')
            with (
                patch(
                    'server.routes.idp._get_integrated_idp_provider',
                    new=AsyncMock(return_value=_fake_integrated_idp_provider()),
                ),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                    return_value=existing,
                ),
                patch(
                    'server.routes.idp._set_password_hash_if_unchanged',
                    new_callable=AsyncMock,
                ),
                patch(
                    'server.routes.idp.UserStore.grant_super_admin',
                    new_callable=AsyncMock,
                ) as mock_grant,
                patch(
                    'server.routes.idp.OrgMemberStore.get_org_member',
                    new_callable=AsyncMock,
                ) as mock_get_member,
                patch(
                    'server.routes.idp.OrgMemberStore.add_user_to_org',
                    new_callable=AsyncMock,
                ) as mock_add,
                _patch_complete_login() as mock_complete,
            ):
                mock_complete.return_value = RedirectResponse('/', status_code=302)
                client.post(
                    f'/oauth/{IDP_INVITE_PATH}',
                    data={
                        'token': token,
                        'password': 'password123',
                        'confirm_password': 'password123',
                    },
                    follow_redirects=False,
                )

        mock_grant.assert_awaited_once_with(str(existing.id))
        mock_get_member.assert_not_awaited()
        mock_add.assert_not_awaited()

    def test_a_super_admin_link_records_the_grant(self, client, jwt_svc):
        # Arrange
        existing = _mock_user(
            user_id=derive_idp_user_id('invitee@example.com'),
            email='invitee@example.com',
            password_hash=None,
        )
        existing.role_id = None
        granted = _mock_user(user_id=str(existing.id), email='invitee@example.com')
        granted.role_id = 2
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com', role='superadmin')
            with (
                _available(),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                    return_value=existing,
                ),
                patch(
                    'server.routes.idp._set_password_hash_if_unchanged',
                    new_callable=AsyncMock,
                ),
                patch(
                    'server.routes.idp.UserStore.grant_super_admin',
                    new_callable=AsyncMock,
                    return_value=granted,
                ),
                _patch_audit_log() as mock_record,
                _patch_complete_login() as mock_complete,
            ):
                mock_complete.return_value = RedirectResponse('/', status_code=302)

                # Act
                _post_invite(client, token)

        # Assert
        assert _recorded_actions(mock_record) == ['instance.super_admin.granted']
        assert mock_record.await_args.kwargs['target_name'] == 'invitee@example.com'

    def test_org_role_is_passed_through_to_ensure_org_membership(self, client, jwt_svc):
        org_id = uuid.uuid4()
        user_id = derive_idp_user_id('invitee@example.com')
        existing = _mock_user(
            user_id=user_id, email='invitee@example.com', password_hash=None
        )
        mock_role = MagicMock(id=42)
        mock_settings = MagicMock()
        mock_settings.agent_settings.llm.api_key.get_secret_value.return_value = (
            'sk-test'
        )

        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com', org_id=org_id, role='owner')
            with (
                patch(
                    'server.routes.idp._get_integrated_idp_provider',
                    new=AsyncMock(return_value=_fake_integrated_idp_provider()),
                ),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                    return_value=existing,
                ),
                patch(
                    'server.routes.idp._set_password_hash_if_unchanged',
                    new_callable=AsyncMock,
                ),
                patch(
                    'server.routes.idp.UserStore.grant_super_admin',
                    new_callable=AsyncMock,
                ) as mock_grant,
                patch(
                    'server.routes.idp.OrgMemberStore.get_org_member',
                    new_callable=AsyncMock,
                    return_value=None,
                ),
                patch(
                    'server.routes.idp.OrgStore.get_org_by_id',
                    new_callable=AsyncMock,
                    return_value=MagicMock(),
                ),
                patch(
                    'server.routes.idp.RoleStore.get_role_by_name',
                    new_callable=AsyncMock,
                    return_value=mock_role,
                ) as mock_get_role,
                patch(
                    'server.routes.idp.OrgService.create_litellm_integration',
                    new_callable=AsyncMock,
                    return_value=mock_settings,
                ),
                patch(
                    'server.routes.idp.OrgMemberStore.add_user_to_org',
                    new_callable=AsyncMock,
                ) as mock_add,
                _patch_complete_login() as mock_complete,
            ):
                mock_complete.return_value = RedirectResponse('/', status_code=302)
                client.post(
                    f'/oauth/{IDP_INVITE_PATH}',
                    data={
                        'token': token,
                        'password': 'password123',
                        'confirm_password': 'password123',
                    },
                    follow_redirects=False,
                )

        mock_grant.assert_not_awaited()
        mock_get_role.assert_awaited_once_with('owner')
        mock_add.assert_awaited_once()
        assert mock_add.call_args.kwargs['role_id'] == mock_role.id


# ── POST /oauth/idp/invite — landing in the org (OHE-3902) ───────────────


class TestInviteAcceptLandsInOrg:
    """An org-scoped sign-up link lands a newly added member in that org
    when they are still parked on their personal workspace."""

    @staticmethod
    def _post(client, token):
        return client.post(
            f'/oauth/{IDP_INVITE_PATH}',
            data={
                'token': token,
                'password': 'password123',
                'confirm_password': 'password123',
            },
            follow_redirects=False,
        )

    @staticmethod
    @contextmanager
    def _org_membership_stores(*, existing_member=None):
        """Back ``_ensure_org_membership`` with stores where the add succeeds."""
        settings = MagicMock()
        settings.agent_settings.llm.api_key.get_secret_value.return_value = 'sk-test'
        with ExitStack() as stack:
            stack.enter_context(
                patch(
                    'server.routes.idp.OrgMemberStore.get_org_member',
                    new_callable=AsyncMock,
                    return_value=existing_member,
                )
            )
            stack.enter_context(
                patch(
                    'server.routes.idp.OrgStore.get_org_by_id',
                    new_callable=AsyncMock,
                    return_value=MagicMock(),
                )
            )
            stack.enter_context(
                patch(
                    'server.routes.idp.RoleStore.get_role_by_name',
                    new_callable=AsyncMock,
                    return_value=MagicMock(id=42),
                )
            )
            stack.enter_context(
                patch(
                    'server.routes.idp.OrgService.create_litellm_integration',
                    new_callable=AsyncMock,
                    return_value=settings,
                )
            )
            stack.enter_context(
                patch(
                    'server.routes.idp.OrgMemberStore.add_user_to_org',
                    new_callable=AsyncMock,
                )
            )
            yield

    def test_new_member_on_personal_workspace_lands_in_the_org(self, client, jwt_svc):
        org_id = uuid.uuid4()
        user_id = derive_idp_user_id('invitee@example.com')
        new_user = _mock_user(user_id=user_id, email='invitee@example.com')
        new_user.current_org_id = new_user.id  # parked on the personal workspace
        refreshed = _mock_user(user_id=user_id, email='invitee@example.com')

        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com', org_id=org_id, role='member')
            with (
                _available(),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                    side_effect=[None, refreshed],
                ),
                patch(
                    'server.routes.idp.UserStore.get_user_by_email',
                    new_callable=AsyncMock,
                    return_value=None,
                ),
                patch(
                    'server.routes.idp.UserStore.create_user',
                    new_callable=AsyncMock,
                    return_value=new_user,
                ),
                patch(
                    'server.routes.idp._set_password_hash_if_unchanged',
                    new_callable=AsyncMock,
                ),
                self._org_membership_stores(),
                patch(
                    'server.routes.idp.UserStore.update_current_org',
                    new_callable=AsyncMock,
                ) as mock_set_org,
                _patch_complete_login() as mock_complete,
            ):
                mock_complete.return_value = RedirectResponse('/', status_code=302)
                response = self._post(client, token)

        assert response.status_code == 302
        mock_set_org.assert_awaited_once_with(str(new_user.id), org_id)
        assert mock_complete.call_args.kwargs['user'] is refreshed

    def test_existing_member_is_not_moved(self, client, jwt_svc):
        org_id = uuid.uuid4()
        existing = _mock_user(
            user_id=derive_idp_user_id('invitee@example.com'),
            email='invitee@example.com',
            password_hash=None,
        )
        existing.current_org_id = existing.id  # parked on the personal workspace

        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com', org_id=org_id, role='member')
            with (
                _available(),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                    return_value=existing,
                ),
                patch(
                    'server.routes.idp._set_password_hash_if_unchanged',
                    new_callable=AsyncMock,
                ),
                self._org_membership_stores(existing_member=MagicMock()),
                patch(
                    'server.routes.idp.UserStore.update_current_org',
                    new_callable=AsyncMock,
                ) as mock_set_org,
                _patch_complete_login() as mock_complete,
            ):
                mock_complete.return_value = RedirectResponse('/', status_code=302)
                response = self._post(client, token)

        assert response.status_code == 302
        mock_set_org.assert_not_awaited()
        assert mock_complete.call_args.kwargs['user'] is existing

    def test_member_already_in_a_team_org_keeps_it(self, client, jwt_svc):
        org_id = uuid.uuid4()
        existing = _mock_user(
            user_id=derive_idp_user_id('invitee@example.com'),
            email='invitee@example.com',
            password_hash=None,
        )
        existing.current_org_id = uuid.uuid4()  # a deliberately chosen team org

        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com', org_id=org_id, role='member')
            with (
                _available(),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                    return_value=existing,
                ),
                patch(
                    'server.routes.idp._set_password_hash_if_unchanged',
                    new_callable=AsyncMock,
                ),
                self._org_membership_stores(),
                patch(
                    'server.routes.idp.UserStore.update_current_org',
                    new_callable=AsyncMock,
                ) as mock_set_org,
                _patch_complete_login() as mock_complete,
            ):
                mock_complete.return_value = RedirectResponse('/', status_code=302)
                response = self._post(client, token)

        assert response.status_code == 302
        mock_set_org.assert_not_awaited()
        assert mock_complete.call_args.kwargs['user'] is existing

    def _follow_link(self, client, jwt_svc, *, existing_member):
        """Follow an Admin role link to an org; return the user, the org id and
        the audit log recorder."""
        org_id = uuid.uuid4()
        user = _mock_user(
            user_id=derive_idp_user_id('invitee@example.com'),
            email='invitee@example.com',
        )
        with _patch_jwt_service(jwt_svc):
            token = _signup_token('invitee@example.com', org_id=org_id, role='admin')
            with (
                _available(),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                    return_value=user,
                ),
                patch(
                    'server.routes.idp._set_password_hash_if_unchanged',
                    new_callable=AsyncMock,
                ),
                self._org_membership_stores(existing_member=existing_member),
                patch(
                    'server.routes.idp.record_member_joined', new_callable=AsyncMock
                ) as mock_joined,
                _patch_complete_login() as mock_complete,
            ):
                mock_complete.return_value = RedirectResponse('/', status_code=302)
                self._post(client, token)
        return user, org_id, mock_joined

    def test_a_new_membership_is_recorded_in_the_audit_log(self, client, jwt_svc):
        user, org_id, mock_joined = self._follow_link(
            client, jwt_svc, existing_member=None
        )

        mock_joined.assert_awaited_once_with(ANY, user, org_id, 'admin')

    def test_an_existing_member_records_nothing_in_the_audit_log(self, client, jwt_svc):
        _, _, mock_joined = self._follow_link(
            client, jwt_svc, existing_member=MagicMock()
        )

        mock_joined.assert_not_awaited()


# ── organization invitations bridged into the sign-up form (OHE-3825) ───


class TestSignupLinkUrlForInvitation:
    """``signup_link_url_for_invitation`` -- how an organization invitation
    link sends a brand-new invitee to the set-password form instead of a
    login form they could never get past."""

    @staticmethod
    async def _url_for(
        email: str = 'invitee@example.com', expires_at: datetime | None = None
    ) -> str | None:
        with patch('server.routes.idp.get_web_url', return_value='http://testserver'):
            return await idp.signup_link_url_for_invitation(
                MagicMock(), email, 'inv-token-123', expires_at or _in_one_day()
            )

    @pytest.mark.asyncio
    async def test_new_user_gets_set_password_url_tied_to_invitation(self, jwt_svc):
        with (
            _available(),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                'server.routes.idp.UserStore.get_user_by_email',
                new_callable=AsyncMock,
                return_value=None,
            ),
            _patch_jwt_service(jwt_svc),
        ):
            url = await self._url_for('Invitee@Example.com')
            assert url is not None
            parsed = urlparse(url)
            link = idp._verify_signup_link_token(parse_qs(parsed.query)['token'][0])

        assert parsed.path == f'/oauth/{IDP_INVITE_PATH}'
        assert link.email == 'invitee@example.com'
        assert link.invitation_token == 'inv-token-123'
        assert link.org_id is None

    @pytest.mark.asyncio
    async def test_link_records_that_there_is_no_account(self, jwt_svc):
        with (
            _available(),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                'server.routes.idp.UserStore.get_user_by_email',
                new_callable=AsyncMock,
                return_value=None,
            ),
            _patch_jwt_service(jwt_svc),
        ):
            url = await self._url_for()
            link = idp._verify_signup_link_token(
                parse_qs(urlparse(url).query)['token'][0]
            )
        assert link.credential_state == idp._CREDENTIAL_STATE_NO_ACCOUNT

    @pytest.mark.asyncio
    async def test_link_lasts_the_shared_expiry_when_the_invitation_outlasts_it(
        self, jwt_svc
    ):
        with (
            _available(),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                'server.routes.idp.UserStore.get_user_by_email',
                new_callable=AsyncMock,
                return_value=None,
            ),
            _patch_jwt_service(jwt_svc),
        ):
            url = await self._url_for(
                expires_at=datetime.now(timezone.utc).replace(tzinfo=None)
                + timedelta(days=30)
            )
        claims = pyjwt.decode(
            parse_qs(urlparse(url).query)['token'][0],
            options={'verify_signature': False},
        )
        assert claims['exp'] - claims['iat'] == SIGNUP_LINK_EXPIRY_HOURS * 3600

    @pytest.mark.asyncio
    async def test_link_never_outlives_the_invitation(self, jwt_svc):
        with (
            _available(),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                'server.routes.idp.UserStore.get_user_by_email',
                new_callable=AsyncMock,
                return_value=None,
            ),
            _patch_jwt_service(jwt_svc),
        ):
            url = await self._url_for(
                expires_at=datetime.now(timezone.utc).replace(tzinfo=None)
                + timedelta(hours=2)
            )
        claims = pyjwt.decode(
            parse_qs(urlparse(url).query)['token'][0],
            options={'verify_signature': False},
        )
        assert 2 * 3600 - 60 <= claims['exp'] - claims['iat'] <= 2 * 3600

    @pytest.mark.asyncio
    async def test_none_when_the_invitation_has_expired(self, jwt_svc):
        with (
            _available(),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                'server.routes.idp.UserStore.get_user_by_email',
                new_callable=AsyncMock,
                return_value=None,
            ),
            _patch_jwt_service(jwt_svc),
        ):
            url = await self._url_for(
                expires_at=datetime.now(timezone.utc).replace(tzinfo=None)
                - timedelta(seconds=1)
            )
        assert url is None

    @pytest.mark.asyncio
    async def test_none_when_email_already_has_an_account(self, jwt_svc):
        """An existing user signs in and the frontend accepts the invitation;
        an invitation link must never double as a password reset."""
        with (
            _available(),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=_mock_user(email='invitee@example.com'),
            ),
            _patch_jwt_service(jwt_svc),
        ):
            assert await self._url_for() is None

    @pytest.mark.asyncio
    async def test_none_when_idp_unavailable(self):
        with (
            _unavailable(),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
            ) as mock_get_by_id,
        ):
            assert await self._url_for() is None
        mock_get_by_id.assert_not_awaited()


class TestInviteAcceptFromOrgInvitation:
    """``POST /oauth/idp/invite`` with a token minted by
    ``signup_link_url_for_invitation`` (``invitation_token`` claim)."""

    @staticmethod
    def _post(client, token):
        return client.post(
            f'/oauth/{IDP_INVITE_PATH}',
            data={
                'token': token,
                'password': 'password123',
                'confirm_password': 'password123',
            },
            follow_redirects=False,
        )

    def test_new_user_joins_the_invited_org(self, client, jwt_svc):
        user_id = derive_idp_user_id('invitee@example.com')
        new_user = _mock_user(user_id=user_id, email='invitee@example.com')
        new_user.current_org_id = new_user.id  # parked on the personal workspace
        refreshed = _mock_user(user_id=user_id, email='invitee@example.com')
        invitation = MagicMock(org_id=uuid.uuid4())

        with _patch_jwt_service(jwt_svc):
            token = _signup_token(
                'invitee@example.com', invitation_token='inv-token-123'
            )
            with (
                _available(),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                    side_effect=[None, refreshed],
                ),
                patch(
                    'server.routes.idp.UserStore.get_user_by_email',
                    new_callable=AsyncMock,
                    return_value=None,
                ),
                patch(
                    'server.routes.idp.UserStore.create_user',
                    new_callable=AsyncMock,
                    return_value=new_user,
                ) as mock_create,
                patch(
                    'server.routes.idp._set_password_hash_if_unchanged',
                    new_callable=AsyncMock,
                ) as mock_set_hash,
                patch(
                    'server.routes.idp.OrgInvitationService.accept_invitation',
                    new_callable=AsyncMock,
                    return_value=invitation,
                ) as mock_accept,
                patch(
                    'server.routes.idp.UserStore.update_current_org',
                    new_callable=AsyncMock,
                ) as mock_set_org,
                patch(
                    'server.routes.idp._ensure_org_membership',
                    new_callable=AsyncMock,
                ) as mock_ensure,
                _patch_complete_login() as mock_complete,
            ):
                mock_complete.return_value = RedirectResponse('/', status_code=302)
                response = self._post(client, token)

        assert response.status_code == 302
        mock_create.assert_awaited_once()
        assert mock_set_hash.call_args.args[0] == str(new_user.id)
        mock_accept.assert_awaited_once_with('inv-token-123', new_user.id)
        mock_set_org.assert_awaited_once_with(str(new_user.id), invitation.org_id)
        mock_ensure.assert_not_awaited()
        mock_complete.assert_awaited_once()
        assert mock_complete.call_args.kwargs['user'] is refreshed
        assert mock_complete.call_args.kwargs['is_new_user'] is True

    def test_the_accepted_invitation_is_recorded_in_the_audit_log(
        self, client, jwt_svc
    ):
        new_user = _mock_user(
            user_id=derive_idp_user_id('invitee@example.com'),
            email='invitee@example.com',
        )
        invitation = MagicMock(org_id=uuid.uuid4())

        with _patch_jwt_service(jwt_svc):
            token = _signup_token(
                'invitee@example.com', invitation_token='inv-token-123'
            )
            with (
                _available(),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                    return_value=None,
                ),
                patch(
                    'server.routes.idp.UserStore.get_user_by_email',
                    new_callable=AsyncMock,
                    return_value=None,
                ),
                patch(
                    'server.routes.idp.UserStore.create_user',
                    new_callable=AsyncMock,
                    return_value=new_user,
                ),
                patch(
                    'server.routes.idp._set_password_hash_if_unchanged',
                    new_callable=AsyncMock,
                ),
                patch(
                    'server.routes.idp.OrgInvitationService.accept_invitation',
                    new_callable=AsyncMock,
                    return_value=invitation,
                ),
                patch(
                    'server.routes.idp.record_invitation_accepted',
                    new_callable=AsyncMock,
                ) as mock_accepted,
                _patch_complete_login() as mock_complete,
            ):
                mock_complete.return_value = RedirectResponse('/', status_code=302)
                self._post(client, token)

        mock_accepted.assert_awaited_once_with(
            ANY, str(new_user.id), invitation, signing_in=new_user
        )

    def test_existing_account_is_sent_to_sign_in_without_password_reset(
        self, client, jwt_svc
    ):
        """The account appeared after the link was followed: hand over to
        the regular flow (sign in, then the frontend accepts the invitation)
        rather than resetting the password the way an admin-minted link
        does."""
        existing = _mock_user(
            email='invitee@example.com', password_hash='existing_hash'
        )
        with _patch_jwt_service(jwt_svc):
            token = _signup_token(
                'invitee@example.com', invitation_token='inv-token-123'
            )
            with (
                _available(),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                    return_value=existing,
                ),
                patch(
                    'server.routes.idp._set_password_hash_if_unchanged',
                    new_callable=AsyncMock,
                ) as mock_set_hash,
                patch(
                    'server.routes.idp.OrgInvitationService.accept_invitation',
                    new_callable=AsyncMock,
                ) as mock_accept,
                _patch_complete_login() as mock_complete,
            ):
                response = self._post(client, token)

        assert response.status_code == 302
        assert response.headers['location'].endswith('/?invitation_token=inv-token-123')
        mock_set_hash.assert_not_awaited()
        mock_accept.assert_not_awaited()
        mock_complete.assert_not_awaited()

    def test_login_completes_when_invitation_cannot_be_accepted(self, client, jwt_svc):
        """A revoked invitation only costs the membership: the account and
        its password already exist, so the login still completes."""
        new_user = _mock_user(
            user_id=derive_idp_user_id('invitee@example.com'),
            email='invitee@example.com',
        )
        with _patch_jwt_service(jwt_svc):
            token = _signup_token(
                'invitee@example.com', invitation_token='inv-token-123'
            )
            with (
                _available(),
                patch(
                    'server.routes.idp.UserStore.get_user_by_id',
                    new_callable=AsyncMock,
                    return_value=None,
                ),
                patch(
                    'server.routes.idp.UserStore.get_user_by_email',
                    new_callable=AsyncMock,
                    return_value=None,
                ),
                patch(
                    'server.routes.idp.UserStore.create_user',
                    new_callable=AsyncMock,
                    return_value=new_user,
                ),
                patch(
                    'server.routes.idp._set_password_hash_if_unchanged',
                    new_callable=AsyncMock,
                ),
                patch(
                    'server.routes.idp.OrgInvitationService.accept_invitation',
                    new_callable=AsyncMock,
                    side_effect=InvitationInvalidError('Invitation has been revoked'),
                ),
                patch(
                    'server.routes.idp.UserStore.update_current_org',
                    new_callable=AsyncMock,
                ) as mock_set_org,
                _patch_complete_login() as mock_complete,
            ):
                mock_complete.return_value = RedirectResponse('/', status_code=302)
                response = self._post(client, token)

        assert response.status_code == 302
        mock_set_org.assert_not_awaited()
        mock_complete.assert_awaited_once()
        assert mock_complete.call_args.kwargs['user'] is new_user


# ── auth_provider_users links ─────────────────────────────────────────────


class TestIdpProviderLinks:
    def test_login_resolves_user_through_link(self, client, link_store):
        # The linked user's id is not the id derived from the email -- only
        # the link can find it.
        linked_user = _mock_user(
            user_id=str(uuid.uuid4()),
            password_hash=hash_password('password<secret-hidden>'),
        )
        link_store.get.return_value = MagicMock(user_id=linked_user.id)

        with (
            _available() as provider,
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new_callable=AsyncMock,
                return_value=linked_user,
            ) as mock_get_by_id,
            patch(
                'server.routes.idp.UserStore.get_user_by_email',
                new_callable=AsyncMock,
                return_value=None,
            ),
            _patch_complete_login() as mock_complete,
        ):
            mock_complete.return_value = RedirectResponse('/', status_code=302)
            client.post(
                f'/oauth/{IDP_LOGIN_PATH}',
                data={
                    'email': 'Dev@Example.com',
                    'password': 'password<secret-hidden>',
                },
                follow_redirects=False,
            )

        link_store.get.assert_awaited_once_with(provider.id, 'dev@example.com')
        mock_get_by_id.assert_awaited_once_with(str(linked_user.id))
        assert mock_complete.call_args.kwargs['user'] is linked_user

    @pytest.mark.asyncio
    async def test_complete_login_links_user_when_no_link_exists(self, link_store):
        user = _mock_user(
            user_id=derive_idp_user_id('dev@example.com'), accepted_tos=None
        )

        await self._complete_login(user)

        link_store.get.assert_awaited_once_with(
            _TEST_IDP_PROVIDER_ID, 'dev@example.com'
        )
        link_store.link.assert_awaited_once_with(
            oauth_provider_id=_TEST_IDP_PROVIDER_ID,
            user_id=user.id,
            external_subject_id='dev@example.com',
            external_email='dev@example.com',
        )

    @pytest.mark.asyncio
    async def test_complete_login_does_not_relink_existing_link(self, link_store):
        user = _mock_user(
            user_id=derive_idp_user_id('dev@example.com'), accepted_tos=None
        )
        link_store.get.return_value = MagicMock(user_id=user.id)

        await self._complete_login(user)

        link_store.link.assert_not_awaited()

    @staticmethod
    async def _complete_login(user):
        with (
            patch('server.routes.idp.UserStore.record_login', new_callable=AsyncMock),
            patch('server.routes.idp._track_idp_login', new_callable=AsyncMock),
            patch('server.routes.idp._set_idp_cookie'),
            patch('server.routes.idp.get_web_url', return_value='http://testserver'),
            patch(
                'server.routes.idp._get_integrated_idp_provider',
                new=AsyncMock(return_value=_fake_integrated_idp_provider()),
            ),
        ):
            return await idp._complete_idp_login(
                request=MagicMock(),
                user=user,
                is_new_user=False,
                email='dev@example.com',
                redirect_url='',
            )


class TestCreatePasswordUser:
    def _post(self, client, **overrides):
        payload = {'email': 'Invitee@Example.COM', 'password': 'password123'}
        payload.update(overrides)
        return client.post('/api/idp/password-users', json=payload)

    def test_404_when_idp_disabled(self, app, client):
        with (
            patch(
                'server.routes.idp._get_integrated_idp_provider',
                new=AsyncMock(return_value=None),
            ),
            _authenticated_as(app, 'admin-1'),
            _superadmin(),
        ):
            response = self._post(client)
        assert response.status_code == 404

    def test_401_when_not_authenticated(self, app, client):
        with _available(), _authenticated_as(app, None):
            response = self._post(client)
        assert response.status_code == 401

    def test_creates_password_user(self, app, client):
        user = _mock_user(email='invitee@example.com')
        result = MagicMock(user=user, created=True, credential_was_reset=False)
        with (
            _available(),
            _authenticated_as(app, 'admin-1'),
            _superadmin(),
            patch(
                'server.routes.idp.create_or_update_integrated_idp_password_user',
                new_callable=AsyncMock,
                return_value=result,
            ) as mock_create,
        ):
            response = self._post(client)

        assert response.status_code == 201
        assert response.json() == {
            'email': 'invitee@example.com',
            'user_id': str(user.id),
            'created': True,
        }
        mock_create.assert_awaited_once()
        assert mock_create.call_args.kwargs['email'] == 'invitee@example.com'
        assert mock_create.call_args.kwargs['password'] == 'password123'
        assert mock_create.call_args.kwargs['reset_existing'] is False

    def test_resets_existing_password_user_with_200(self, app, client):
        user = _mock_user(email='invitee@example.com')
        result = MagicMock(user=user, created=False, credential_was_reset=True)
        with (
            _available(),
            _authenticated_as(app, 'admin-1'),
            _superadmin(),
            patch(
                'server.routes.idp.create_or_update_integrated_idp_password_user',
                new_callable=AsyncMock,
                return_value=result,
            ) as mock_create,
        ):
            response = self._post(client, reset=True)

        assert response.status_code == 200
        assert response.json()['created'] is False
        assert mock_create.call_args.kwargs['reset_existing'] is True

    @pytest.mark.parametrize(
        ('created', 'action'),
        [(True, 'user.created'), (False, 'auth.password.set')],
        ids=['new_account', 'existing_account'],
    )
    def test_a_password_user_is_recorded_without_the_password(
        self, app, client, created, action
    ):
        # Arrange
        user = _mock_user(email='invitee@example.com')
        result = MagicMock(user=user, created=created, credential_was_reset=not created)
        with (
            _available(),
            _authenticated_as(app, 'admin-1'),
            _superadmin(),
            patch(
                'server.routes.idp.create_or_update_integrated_idp_password_user',
                new_callable=AsyncMock,
                return_value=result,
            ),
            _patch_audit_log() as mock_record,
        ):
            # Act
            self._post(client, reset=not created)

        # Assert: the Super Admin is the actor and the account is the target.
        recorded = mock_record.await_args.kwargs
        assert (recorded['action'], recorded['user_id'], recorded['org_id']) == (
            action,
            'admin-1',
            None,
        )
        assert (recorded['target_id'], recorded['target_name']) == (
            str(user.id),
            'invitee@example.com',
        )
        assert recorded['signing_in'] is None
        assert 'password123' not in str(mock_record.await_args)

    def test_conflict_when_existing_user_requires_explicit_reset(self, app, client):
        with (
            _available(),
            _authenticated_as(app, 'admin-1'),
            _superadmin(),
            patch(
                'server.routes.idp.create_or_update_integrated_idp_password_user',
                new_callable=AsyncMock,
                side_effect=idp.IntegratedIdpUserConflictError('invitee@example.com'),
            ),
        ):
            response = self._post(client)

        assert response.status_code == 409
        assert 'already exists' in response.json()['detail']

    def test_rejects_non_permitted_email(self, app, client):
        with (
            _available(details=_E2E_ONLY),
            _authenticated_as(app, 'admin-1'),
            _superadmin(),
            patch(
                'server.routes.idp.create_or_update_integrated_idp_password_user',
                new_callable=AsyncMock,
            ) as mock_create,
        ):
            response = self._post(client, email='alice@example.com')

        assert response.status_code == 400
        mock_create.assert_not_awaited()

    def test_user_limit_returns_403(self, app, client):
        with (
            _available(),
            _authenticated_as(app, 'admin-1'),
            _superadmin(),
            patch(
                'server.routes.idp.create_or_update_integrated_idp_password_user',
                new_callable=AsyncMock,
                side_effect=UserLimitReachedError(1),
            ),
        ):
            response = self._post(client)

        assert response.status_code == 403
        assert "license's user limit" in response.json()['detail']


class TestCreateSignupLinkUserLimit:
    def test_403_for_a_new_email_at_the_user_limit(self, app, client, jwt_svc):
        with (
            _available(),
            _authenticated_as(app, 'admin-1'),
            _superadmin(),
            _patch_jwt_service(jwt_svc),
            patch(
                'server.routes.idp.UserStore.get_user_by_email',
                new=AsyncMock(return_value=None),
            ),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new=AsyncMock(return_value=None),
            ),
            patch(
                'server.routes.idp.check_can_add_user',
                new=AsyncMock(side_effect=UserLimitReachedError(1)),
            ),
        ):
            response = client.post(
                '/api/idp/signup-links', json={'email': 'new@example.com'}
            )
        assert response.status_code == 403
        assert "license's user limit" in response.json()['detail']

    def test_mints_a_reset_link_for_an_existing_user_at_the_limit(
        self, app, client, jwt_svc
    ):
        check = AsyncMock(side_effect=UserLimitReachedError(1))
        with (
            _available(),
            _authenticated_as(app, 'admin-1'),
            _superadmin(),
            _patch_jwt_service(jwt_svc),
            patch(
                'server.routes.idp.UserStore.get_user_by_email',
                new=AsyncMock(return_value=_mock_user(email='kept@example.com')),
            ),
            patch(
                'server.routes.idp.UserStore.get_user_by_id',
                new=AsyncMock(return_value=None),
            ),
            patch('server.routes.idp.check_can_add_user', new=check),
        ):
            response = client.post(
                '/api/idp/signup-links', json={'email': 'kept@example.com'}
            )
        assert response.status_code == 201
        check.assert_not_awaited()
