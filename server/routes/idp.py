"""Local password-based IDP — pretends to be a regular OAuth v2 IDP.

This module provides a login path that does **not** depend on Keycloak or any
external identity provider. It is intended for self-hosted installs that have
no real IDP configured yet, with their first administrator account bootstrapped
directly, instead of standing up an external IDP just to get started.

**Design**: this IDP plugs into the existing OAuth v2 flow as if it were a
regular IDP provider, and (since migration 179, reshaped by migration 186)
*is* one: a real row in ``auth_providers`` (``kind='PasswordProviderDetails'``)
seeded once from the ``ENABLE_INTEGRATED_IDP`` env var, rather than an
in-memory sentinel re-checked on every request. This removes the need to
special-case it anywhere: whether it is "available" is simply whether that
row exists (``_get_integrated_idp_provider``), and every session
authenticated through it carries the row's real id wherever a provider id is
needed, including the ``openhands_auth`` cookie — the same as a real
external IDP. Subsequent enable/disable goes through the ``auth_providers``
CRUD API (``server.routes.oauth_providers_admin``), not this env var (which
is only read by the migration).

* ``AuthProviderStore.get_first_idp()`` picks whichever ``is_idp`` row was
  created most recently — no special-casing of the integrated IDP vs. a
  configured real IDP.
* ``GET /oauth/idp-login`` redirects to ``/oauth/{id}/login`` for that row,
  which ``oauth_v2`` intercepts (by ``kind``, not by id) and redirects to
  the fixed ``/oauth/idp/login`` page served by this module.
* Unlike a real IDP, this one requires a **password**: ``GET
  /oauth/idp/login`` and ``GET /oauth/idp/signup`` serve HTML
  email+password forms; the corresponding ``POST`` routes verify credentials
  (sign-in) or create an account (sign-up) and set the same ``openhands_auth``
  JWT cookie the real OAuth v2 callback uses. Passwords are hashed with
  Argon2id (``server.auth.password_hashing``) and stored in
  ``User.password_hash`` — never sent anywhere but this process, and never
  accepted via query string/GET.

**Account creation is admin-only, not self-service.** The sign-up form exists
solely to bootstrap the *first* super admin on a fresh installation
(``UserStore.create_user`` already designates the first user in an empty
database as super admin) — or to finish bootstrapping one who already exists
but has no password yet (e.g. a super admin backfilled by migration 138 on
an installation that predates ``User.password_hash``, or one who has only
ever signed in through a real IDP). The gate is
``UserStore.has_super_admin_with_password()``, not
``UserStore.has_super_admin()``: a super admin *row* existing is not enough
to hide this form — only a super admin who can actually log in with a
password is. Once that's true, ``/oauth/idp/signup`` redirects to the
login page instead of rendering — every subsequent account must be created
by a super admin through the existing user-management APIs, not through
self-service sign-up. Symmetrically, while no super admin has a password
yet, ``/oauth/idp/login`` redirects to the sign-up (bootstrap) page,
since there is no account that can log in. Submitting sign-up updates the
password on a matching existing user (found by derived id, then by email —
e.g. the passwordless super admin itself) instead of creating a new one;
only a genuinely new email creates a brand-new account.

**Admin-issued sign-up / password-reset links (OHE-3510).** Once the
bootstrap super admin exists, every *subsequent* account is created
out-of-band, and any account's password can be reset the same way: a super
admin calls ``POST /api/idp/signup-links`` (gated by the instance-level
``CREATE_SIGNUP_LINK`` permission) to mint a link naming a target email and
a ``role`` to grant, carried as a signed, ``SIGNUP_LINK_EXPIRY_HOURS``-hour
JWT — no server-side state, so there is nothing to clean up, and no
password ever passes through the admin. A link works once: it names the
credential state of the account when it was minted (see
``_credential_state``), and setting the password changes that state. The
recipient follows the link to
``GET``/``POST /oauth/idp/invite``, which verifies the token and lets them
choose their own password before logging in. If the email belongs to an
existing account, this **resets that account's password** (even if it
already had one) rather than refusing — this is the only password-reset
path this IDP has, self-service or otherwise. A genuinely new email
instead creates a brand-new account, exactly as ``/oauth/idp/signup`` does
for the bootstrap super admin. ``role`` is one of the org-scoped roles
(``member`` / ``admin`` / ``owner`` — only meaningful together with an
``org_id``, which the recipient is added to with that role) or the
instance-level ``superadmin`` (never combined with an ``org_id``, since it
grants the same cross-organization ``user.role_id`` the minting caller
itself holds — see ``server.routes.super_admins``). See the "admin-issued
sign-up links" section below for the full design.

When no integrated-IDP row exists (``ENABLE_INTEGRATED_IDP`` was unset when
migration 179 ran, or an admin later removed/disabled the row), every route in
this module returns ``404``. On cloud, the first-admin bootstrap form is
suppressed even when the row exists; cloud password login is intended for
super-admin-created users only.

**This IDP is not a substitute for a real identity provider** (no rate
limiting, no email verification, no self-service "forgot password" flow —
only the admin-issued link above, no MFA). Keep production exposure narrow,
for example with ``PasswordProviderDetails.permitted_email_patterns`` and
super-admin-created accounts rather than open self-service signup.
"""

from __future__ import annotations

import hashlib
import html
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode

import jwt as pyjwt
from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, EmailStr, Field, field_validator

from openhands.app_server.services.jwt_service import JwtAudience
from openhands.app_server.settings.settings_models import agent_llm
from openhands.app_server.user_auth import get_user_id, reject_service_account
from openhands.app_server.utils.logger import openhands_logger as logger
from server.auth.authorization import Permission, authorize_permission
from server.auth.constants import SUPER_ADMIN_EMAILS
from server.auth.integrated_idp_identity import derive_idp_user_id
from server.auth.oauth_v2_refresh import (
    create_oauth_v2_cookie_payload,
    sign_oauth_v2_cookie,
)
from server.auth.password_hashing import (
    MIN_PASSWORD_LENGTH,
    hash_password,
    verify_password,
)
from server.auth.session_cookies import OAUTH_V2_COOKIE_NAME
from server.auth.terms_of_service import has_accepted_current_tos
from server.constants import (
    DEPLOYMENT_MODE,
    ROLE_ADMIN,
    ROLE_MEMBER,
    ROLE_OWNER,
    SIGNUP_LINK_EXPIRY_HOURS,
)
from server.licensing.limits import UserLimitReachedError, check_can_add_user
from server.routes.org_invitation_models import (
    EmailMismatchError,
    InvitationExpiredError,
    InvitationInvalidError,
    UserAlreadyMemberError,
)
from server.services.audit_service import (
    AUTH_LOGIN_SUCCEEDED,
    AUTH_PASSWORD_SET,
    CATEGORY_AUTH,
    CATEGORY_INSTANCE,
    CATEGORY_USER,
    SUPER_ADMIN_GRANTED,
    TARGET_SIGNUP_LINK,
    TARGET_USER,
    USER_CREATED,
    USER_SIGNUP_LINK_CREATED,
    record_audit_event,
    record_auth_event,
    record_default_org_change,
    record_invitation_accepted,
    record_member_joined,
    record_sign_in_refused,
)
from server.services.integrated_idp_user_service import (
    IntegratedIdpUserConflictError,
    IntegratedIdpUserDisabledError,
    create_or_update_integrated_idp_password_user,
)
from server.services.org_invitation_service import OrgInvitationService
from server.utils.rate_limit_utils import (
    RATE_LIMIT_SET_PASSWORD_IP_SECONDS,
    RATE_LIMIT_SET_PASSWORD_USER_SECONDS,
    check_rate_limit_by_user_id,
)
from server.utils.url_utils import get_cookie_domain, get_cookie_samesite, get_web_url
from storage.auth_provider import AuthProvider
from storage.auth_provider_details import PasswordProviderDetails
from storage.auth_provider_store import AuthProviderStore
from storage.auth_provider_user_store import AuthProviderUserStore
from storage.default_org_service import DefaultOrgBootstrapService, MembershipOutcome
from storage.org_member_store import OrgMemberStore
from storage.org_service import OrgService
from storage.org_store import OrgStore
from storage.role_store import RoleStore
from storage.user import User
from storage.user_store import UserStore, is_super_admin_email

idp_router = APIRouter(prefix='/oauth', tags=['IDP'])

# Fixed path segments for the dev IDP's own login/signup pages — not keyed by
# the provider's DB id. ``server.routes.oauth_v2`` redirects here once it
# intercepts a login/callback for the ``PasswordProviderDetails`` row. Named
# "idp" rather than "dev-idp" because this is an integrated IDP offered to
# customers who are evaluating the product or have no real IDP of their own,
# not merely a developer-only tool.
IDP_LOGIN_PATH = 'idp/login'
IDP_SIGNUP_PATH = 'idp/signup'
# Super-admin-issued, one-time sign-up link: GET renders a set-password form
# (email pre-filled from the signed token, not user-editable), POST verifies
# the token and claims/creates the account. See "admin-issued sign-up links"
# section below for the full design.
IDP_INVITE_PATH = 'idp/invite'

# ``purpose`` claim embedded in sign-up link tokens, checked by
# ``_verify_signup_link_token`` so a token minted for some other purpose
# (e.g. a future use of the shared ``JwtService``) can never be replayed
# here as a sign-up link.
_SIGNUP_LINK_PURPOSE = 'idp_signup_link'

# Conceptual ``role`` claim value that grants the instance-level super-admin
# role on accept, rather than adding the recipient to an organization. Not a
# row in ``role`` -- mirrors ``server.auth.authorization.super_role_name``,
# which labels the same ``admin`` role row "superadmin" when referenced via
# ``user.role_id`` instead of ``org_member.role_id``.
_SIGNUP_LINK_ROLE_SUPERADMIN = 'superadmin'

# The org-scoped roles a sign-up link may grant membership as -- real rows
# in the ``role`` table, assignable via ``org_member.role_id``.
_SIGNUP_LINK_ORG_ROLES = frozenset({ROLE_MEMBER, ROLE_ADMIN, ROLE_OWNER})

# Every ``role`` value ``POST /api/idp/signup-links`` accepts.
_SIGNUP_LINK_ROLES = _SIGNUP_LINK_ORG_ROLES | {_SIGNUP_LINK_ROLE_SUPERADMIN}


@dataclass(frozen=True)
class SignupLinkPayload:
    """Decoded contents of a verified admin-issued sign-up link token."""

    email: str
    org_id: uuid.UUID | None
    # One of ``_SIGNUP_LINK_ROLES``: an org-scoped role (meaningful only
    # together with ``org_id``) or ``_SIGNUP_LINK_ROLE_SUPERADMIN`` (always
    # paired with ``org_id is None``).
    role: str
    # Set when the link was minted from a pending organization invitation
    # (``signup_link_url_for_invitation``) rather than by a super admin: the
    # invitation's own token, accepted once the recipient has set their
    # password (``idp_invite_accept``). Such links never carry an ``org_id``
    # -- the invitation holds the org and role.
    invitation_token: str | None = None
    # ``_credential_state`` of the account when the link was minted. ``None``
    # for links minted before this claim existed, which are not checked.
    credential_state: str | None = None


# ``_credential_state`` values for an email with no account and for an account
# that has no password yet; any other value fingerprints a password hash.
_CREDENTIAL_STATE_NO_ACCOUNT = 'new'
_CREDENTIAL_STATE_NO_PASSWORD = 'nopw'


def _credential_state(user: User | None) -> str:
    """What a sign-up link has to find to still be valid.

    Embedded in the link as the ``sv`` claim when it is minted and compared
    when it is used (the scheme of Django's password-reset tokens). Setting a
    password changes the account's state, so the link that did it, and every
    other link minted for the same account earlier, stop working without any
    server-side record of used links.
    """
    if user is None:
        return _CREDENTIAL_STATE_NO_ACCOUNT
    if user.password_hash is None:
        return _CREDENTIAL_STATE_NO_PASSWORD
    return hashlib.sha256(user.password_hash.encode()).hexdigest()[:32]


def _create_signup_link_token(
    email: str,
    org_id: uuid.UUID | None = None,
    role: str = ROLE_MEMBER,
    invitation_token: str | None = None,
    *,
    credential_state: str,
    expires_in: timedelta = timedelta(hours=SIGNUP_LINK_EXPIRY_HOURS),
) -> str:
    """Sign a JWT for an admin-issued sign-up link.

    Carries the invited ``email``, the ``role`` to grant on accept (an
    org-scoped role alongside ``org_id``, see ``_ensure_org_membership``,
    or ``_SIGNUP_LINK_ROLE_SUPERADMIN`` to grant the instance-level
    super-admin role instead), and a ``purpose`` claim, plus the standard
    ``iat``/``exp`` claims added by ``JwtService.create_jws_token``.
    ``invitation_token`` ties a link minted for an organization invitation
    to that invitation (see ``SignupLinkPayload``). ``credential_state`` is
    the ``_credential_state`` of the account the link is for.
    Expires after ``expires_in`` — enforced by
    ``JwtService.verify_jws_token`` (via the underlying ``jwt.decode``),
    not by any separate check here.
    """
    from storage.encrypt_utils import get_jwt_service

    payload: dict[str, str] = {
        'purpose': _SIGNUP_LINK_PURPOSE,
        'email': email,
        'role': role,
        'sv': credential_state,
    }
    if org_id is not None:
        payload['org_id'] = str(org_id)
    if invitation_token is not None:
        payload['invitation_token'] = invitation_token
    return get_jwt_service().create_jws_token(
        payload,
        expires_in=expires_in,
        audience=JwtAudience.SIGNUP_LINK,
    )


def _verify_signup_link_token(token: str) -> SignupLinkPayload:
    """Verify a sign-up link JWT and return its decoded payload.

    Raises ``ValueError`` uniformly for every failure mode a caller needs
    to treat the same way: bad signature, malformed token, expired ``exp``
    (``JwtService.verify_jws_token`` surfaces this as
    ``jwt.ExpiredSignatureError``, a subclass of ``jwt.InvalidTokenError``),
    a token minted for a different purpose, a malformed ``org_id``, or an
    unrecognized ``role``.

    ``role`` defaults to ``ROLE_MEMBER`` when absent so links minted before
    this claim existed keep working exactly as before.
    """
    from storage.encrypt_utils import get_jwt_service

    try:
        payload = get_jwt_service().verify_jws_token(
            token,
            audience=JwtAudience.SIGNUP_LINK,
        )
    except (ValueError, pyjwt.InvalidTokenError) as exc:
        raise ValueError('Invalid or expired sign-up link') from exc
    if payload.get('purpose') != _SIGNUP_LINK_PURPOSE:
        raise ValueError('Invalid sign-up link')
    email = payload.get('email')
    if not email or not isinstance(email, str):
        raise ValueError('Invalid sign-up link')

    org_id: uuid.UUID | None = None
    org_id_raw = payload.get('org_id')
    if org_id_raw is not None:
        try:
            org_id = uuid.UUID(str(org_id_raw))
        except ValueError as exc:
            raise ValueError('Invalid sign-up link') from exc

    role = payload.get('role') or ROLE_MEMBER
    if role not in _SIGNUP_LINK_ROLES:
        raise ValueError('Invalid sign-up link')

    invitation_token = payload.get('invitation_token')
    if invitation_token is not None and not isinstance(invitation_token, str):
        raise ValueError('Invalid sign-up link')

    credential_state = payload.get('sv')
    if credential_state is not None and not isinstance(credential_state, str):
        raise ValueError('Invalid sign-up link')

    return SignupLinkPayload(
        email=email.strip().lower(),
        org_id=org_id,
        role=role,
        invitation_token=invitation_token,
        credential_state=credential_state,
    )


def _signup_link_already_used(link: SignupLinkPayload, existing: User | None) -> bool:
    """Whether the account no longer is what the link was minted for."""
    return (
        link.credential_state is not None
        and link.credential_state != _credential_state(existing)
    )


async def _get_integrated_idp_provider(
    *, enabled_only: bool = True
) -> AuthProvider | None:
    """Return the integrated/password IDP's ``auth_providers`` row, if any.

    The single source of truth for whether the integrated IDP is available
    and, when it is, which row backs it: used both to gate every route in
    this module (``is_idp_available`` / ``_require_idp_available``) and to
    resolve the id baked into the ``openhands_auth`` cookie at login
    (``_complete_idp_login``), so the two can never disagree.

    ``enabled_only`` defaults to ``True``: an admin can switch this IDP off
    through the ``auth_providers`` admin API, which must hide it from the
    login screen and 404 its routes. Pass ``False`` when resolving a session
    that was already established -- disabling the row must not invalidate
    existing logins.
    """
    provider = await AuthProviderStore().get_first_by_kind(
        PasswordProviderDetails.__name__
    )
    if provider is not None and enabled_only and not provider.enabled:
        return None
    return provider


async def is_idp_available() -> bool:
    """Whether the dev IDP login path is available on this deployment.

    Governed solely by whether migration 179 seeded an ``auth_providers``
    row for it (which it only does when ``ENABLE_INTEGRATED_IDP`` was set at
    migration time) and whether an admin has since enabled that row. Whether
    a real IDP is *also* configured does not affect availability.
    """
    return await _get_integrated_idp_provider() is not None


# ── dev IDP login / sign-up forms (served as HTML, no frontend changes) ────


_ERROR_MESSAGES = {
    'invalid_credentials': 'Invalid email or password.',
    'email_taken': (
        'An account with that email already exists. Try signing in instead.'
    ),
    'password_too_short': (
        f'Password must be at least {MIN_PASSWORD_LENGTH} characters.'
    ),
    'password_mismatch': 'Passwords do not match.',
    'email_not_permitted': ('Password login is not available for this email address.'),
    'superadmin_exists': (
        'An administrator account already exists. Please sign in instead.'
    ),
    'link_invalid': (
        'This sign-up link is invalid or has expired. '
        'Please ask an administrator for a new one.'
    ),
    'link_used': (
        'This link has already been used. Please ask an administrator for a new one.'
    ),
    'user_limit_reached': 'This install has reached its license user limit.',
}

_FORM_CSS = """    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
            background: #1a1a1a; color: #fff; display: flex; align-items: center;
            justify-content: center; min-height: 100vh; margin: 0; }}
    .card {{ background: #262626; border-radius: 12px; padding: 40px;
             max-width: 400px; width: 100%; box-sizing: border-box; }}
    h1 {{ font-size: 24px; font-weight: 500; margin: 0 0 8px; }}
    p.desc {{ color: #a3a3a3; font-size: 14px; margin: 0 0 24px; }}
    label {{ display: block; font-size: 14px; color: #a3a3a3; margin-bottom: 6px;
             margin-top: 16px; }}
    label:first-of-type {{ margin-top: 0; }}
    input {{ width: 100%; box-sizing: border-box; padding: 10px 12px; border-radius: 6px;
             border: 1px solid #404040; background: transparent; color: #fff;
             font-size: 14px; outline: none; }}
    input:focus {{ border-color: #6366f1; }}
    input[readonly] {{ color: #a3a3a3; }}
    .value-display {{ width: 100%; box-sizing: border-box; padding: 10px 12px;
             border-radius: 6px; border: 1px solid #404040; background: transparent;
             color: #a3a3a3; font-size: 14px; margin: 0; word-break: break-all; }}
    button {{ width: 100%; margin-top: 20px; padding: 10px; border-radius: 6px;
              border: none; background: #fff; color: #1a1a1a; font-size: 14px;
              font-weight: 500; cursor: pointer; }}
    button:hover {{ opacity: 0.9; }}
    .error {{ margin-top: 0; margin-bottom: 16px; padding: 10px; border-radius: 6px;
              background: rgba(239, 68, 68, 0.1); border: 1px solid rgba(239, 68, 68, 0.3);
              color: #ef4444; font-size: 13px; }}
"""

_FORM_HTML_TEMPLATE = (
    """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>OpenHands — {mode_title}</title>
  <style>
"""
    + _FORM_CSS
    + """  </style>
</head>
<body>
  <div class="card">
    <h1>{mode_title}</h1>
    <p class="desc">{description}</p>
    {error_html}
    <form method="POST" action="{form_action}">
      <input type="hidden" name="redirect_url" value="{redirect_url}">
      <label for="email">Email</label>
      <input type="email" id="email" name="email" placeholder="you@example.com"
             value="{email}" required autofocus>
      <label for="password">Password</label>
      <input type="password" id="password" name="password" required
             minlength="{min_password_length}">
      {confirm_password_html}
      <button type="submit">{submit_label}</button>
    </form>
  </div>
</body>
</html>"""
)

_CONFIRM_PASSWORD_HTML = """      <label for="confirm_password">Confirm password</label>
      <input type="password" id="confirm_password" name="confirm_password" required
             minlength="{min_password_length}">
"""

_INVITE_FORM_HTML_TEMPLATE = (
    """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>OpenHands — Set Your Password</title>
  <style>
"""
    + _FORM_CSS
    + """  </style>
</head>
<body>
  <div class="card">
    <h1>Set Your Password</h1>
    <p class="desc">Choose a password to access your OpenHands account.</p>
    {error_html}
    <form method="POST" action="{form_action}">
      <input type="hidden" name="token" value="{token}">
      <label>Email</label>
      <p class="value-display">{email}</p>
      <label for="password">Password</label>
      <input type="password" id="password" name="password" required
             minlength="{min_password_length}" autofocus>
      <label for="confirm_password">Confirm password</label>
      <input type="password" id="confirm_password" name="confirm_password" required
             minlength="{min_password_length}">
      <button type="submit">Set password and sign in</button>
    </form>
  </div>
</body>
</html>"""
)


def _render_form(
    *,
    mode: str,
    web_url: str,
    redirect_url: str,
    error: str = '',
    email: str = '',
) -> str:
    """Render the login or admin-account-creation HTML form.

    ``mode`` is ``'login'`` or ``'signup'`` — selects the form action, the
    title/description, and whether a confirm-password field is shown.
    Neither form links to the other: while no super admin exists, sign-up
    (account bootstrap) is the only option; once one exists, login is the
    only option (see the route handlers for the redirect logic).
    """
    is_signup = mode == 'signup'
    form_action = f'{web_url}/oauth/{IDP_SIGNUP_PATH if is_signup else IDP_LOGIN_PATH}'
    error_html = ''
    if error:
        message = _ERROR_MESSAGES.get(error, 'Something went wrong. Please try again.')
        error_html = f'<div class="error">{message}</div>'

    return _FORM_HTML_TEMPLATE.format(
        mode_title='Create Admin Account' if is_signup else 'Sign In',
        description=(
            'Create the first administrator account for this installation. '
            'This is a new local account, separate from your Customer Center login.'
            if is_signup
            else 'Sign in to your OpenHands account.'
        ),
        error_html=error_html,
        form_action=form_action,
        redirect_url=redirect_url,
        email=email,
        min_password_length=MIN_PASSWORD_LENGTH,
        confirm_password_html=(
            _CONFIRM_PASSWORD_HTML.format(min_password_length=MIN_PASSWORD_LENGTH)
            if is_signup
            else ''
        ),
        submit_label='Create admin account' if is_signup else 'Sign in',
    )


def _render_invite_form(
    *, web_url: str, token: str, email: str, error: str = ''
) -> str:
    """Render the set-password form for an admin-issued sign-up link.

    Unlike ``_render_form``, the email is shown as plain, non-editable text
    (sourced from the verified token, never user-editable, and not part of
    the submitted form at all — see ``idp_invite_accept``) and the form
    carries the token itself rather than a ``redirect_url``: there is no
    "sign in" sibling page to link to, since a given link is either usable
    or it isn't.
    """
    error_html = ''
    if error:
        message = _ERROR_MESSAGES.get(error, 'Something went wrong. Please try again.')
        error_html = f'<div class="error">{message}</div>'

    return _INVITE_FORM_HTML_TEMPLATE.format(
        error_html=error_html,
        form_action=f'{web_url}/oauth/{IDP_INVITE_PATH}',
        token=token,
        email=html.escape(email),
        min_password_length=MIN_PASSWORD_LENGTH,
    )


async def _require_idp_available() -> AuthProvider:
    provider = await _get_integrated_idp_provider()
    if provider is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='Password login is not available',
        )
    return provider


async def _should_offer_bootstrap_signup() -> bool:
    """Whether the first-admin bootstrap form should be reachable."""
    if DEPLOYMENT_MODE == 'cloud':
        return False
    return not await UserStore.has_super_admin_with_password()


async def _find_existing_user(provider: AuthProvider, email: str) -> User | None:
    """Resolve the user behind a password-IDP identity (the normalized email).

    The ``auth_provider_users`` link is checked first; accounts that predate
    it are found by derived id, then by email, and get linked on their next
    successful login (``_complete_idp_login``).
    """
    link = await AuthProviderUserStore().get(provider.id, email)
    if link is not None:
        return await UserStore.get_user_by_id(str(link.user_id))
    user = await UserStore.get_user_by_id(derive_idp_user_id(email))
    if user is None:
        user = await UserStore.get_user_by_email(email)
    return user


def _email_permitted(provider: AuthProvider, email: str) -> bool:
    """Whether the provider's ``permitted_email_patterns`` allow ``email``."""
    details = provider.details
    assert isinstance(details, PasswordProviderDetails)
    return details.permits_email(email)


def _mode_redirect(web_url: str, *, mode: str, redirect_url: str) -> RedirectResponse:
    """Redirect to the login/sign-up form, with no error, preserving ``redirect_url``.

    Used to steer the caller to whichever of the two pages is currently the
    "only option" (see module docstring): sign-up while no super admin
    exists yet, login once one does.
    """
    path = IDP_SIGNUP_PATH if mode == 'signup' else IDP_LOGIN_PATH
    target = f'{web_url}/oauth/{path}'
    if redirect_url:
        target = f'{target}?{urlencode({"redirect_url": redirect_url})}'
    return RedirectResponse(target, status_code=302)


@idp_router.get(f'/{IDP_LOGIN_PATH}')
async def idp_login_form(
    request: Request,
    redirect_url: str = '',
    error: str = '',
):
    """Serve the email+password login form.

    Returns ``404`` if this IDP is not available (see ``is_idp_available``).
    On self-hosted installs, redirects to the sign-up (bootstrap) page if no
    super admin can log in with a password yet. Cloud always shows login so
    admin-created password accounts can sign in without exposing admin creation.
    """
    await _require_idp_available()
    web_url = get_web_url(request)
    if await _should_offer_bootstrap_signup():
        return _mode_redirect(web_url, mode='signup', redirect_url=redirect_url)
    html = _render_form(
        mode='login', web_url=web_url, redirect_url=redirect_url, error=error
    )
    return HTMLResponse(content=html)


@idp_router.get(f'/{IDP_SIGNUP_PATH}')
async def idp_signup_form(
    request: Request,
    redirect_url: str = '',
    error: str = '',
):
    """Serve the email+password admin-account-creation form.

    Returns ``404`` if this IDP is not available (see ``is_idp_available``).
    Redirects to the login page once a super admin can already log in with a
    password — self-service account creation is bootstrap-only; every
    subsequent account is created by a super admin, not through this form.
    A super admin *row* existing with no password set yet (e.g. backfilled
    before ``User.password_hash`` existed) does **not** hide this form — it
    is still needed to finish that super admin's bootstrap.
    """
    await _require_idp_available()
    web_url = get_web_url(request)
    if not await _should_offer_bootstrap_signup():
        return _mode_redirect(web_url, mode='login', redirect_url=redirect_url)
    html = _render_form(
        mode='signup', web_url=web_url, redirect_url=redirect_url, error=error
    )
    return HTMLResponse(content=html)


def _form_redirect(
    web_url: str, *, mode: str, error: str, redirect_url: str
) -> RedirectResponse:
    """Redirect back to the login/sign-up form with an error message."""
    path = IDP_SIGNUP_PATH if mode == 'signup' else IDP_LOGIN_PATH
    params = {'error': error}
    if redirect_url:
        params['redirect_url'] = redirect_url
    target = f'{web_url}/oauth/{path}?{urlencode(params)}'
    return RedirectResponse(target, status_code=302)


@idp_router.post(f'/{IDP_LOGIN_PATH}')
async def idp_login(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    redirect_url: str = Form(''),
):
    """Verify email + password and complete the login.

    Returns ``404`` if this IDP is not available. On self-hosted installs,
    redirects to the sign-up (bootstrap) page if no super admin can log in with
    a password yet; cloud still attempts password login for admin-created
    accounts. On invalid credentials, redirects back to the login form with an
    error
    instead of failing the request outright — there is nothing sensitive to
    protect by distinguishing "no such account" from "wrong password" here.
    """
    provider = await _require_idp_available()
    web_url = get_web_url(request)
    if await _should_offer_bootstrap_signup():
        return _mode_redirect(web_url, mode='signup', redirect_url=redirect_url)
    email_str = email.strip().lower()

    if not _email_permitted(provider, email_str):
        logger.info('idp:login_email_not_permitted', extra={'email': email_str})
        await record_sign_in_refused(
            request, provider.title, 'email_not_permitted', email=email_str
        )
        return _form_redirect(
            web_url,
            mode='login',
            error='email_not_permitted',
            redirect_url=redirect_url,
        )

    user = await _find_existing_user(provider, email_str)

    if (
        user is None
        or not user.password_hash
        or not verify_password(password, user.password_hash)
    ):
        logger.info('idp:login_failed', extra={'email': email_str})
        await record_sign_in_refused(
            request,
            provider.title,
            'invalid_credentials',
            user=user,
            email=email_str,
        )
        return _form_redirect(
            web_url,
            mode='login',
            error='invalid_credentials',
            redirect_url=redirect_url,
        )

    if user.is_disabled or user.deletion_pending:
        # ``_complete_idp_login`` turns the account away. The refusal is
        # recorded here, where the identity provider is at hand.
        await record_sign_in_refused(
            request, provider.title, 'account_disabled', user=user
        )

    return await _complete_idp_login(
        request=request,
        user=user,
        is_new_user=False,
        email=email_str,
        redirect_url=redirect_url,
    )


async def _record_account_event(
    request: Request,
    action: str,
    category: str,
    user: User,
    actor_id: str | None = None,
) -> None:
    """Record an instance-wide audit event about ``user``'s account.

    ``actor_id`` is the Super Admin who made the request. Without one, the
    user is signing up and is the actor of their own event.
    """
    await record_audit_event(
        request,
        user_id=actor_id or str(user.id),
        org_id=None,
        action=action,
        category=category,
        target_type=TARGET_USER,
        target_id=str(user.id),
        target_name=user.email or str(user.id),
        signing_in=None if actor_id else user,
    )


@idp_router.post(f'/{IDP_SIGNUP_PATH}')
async def idp_signup(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    confirm_password: str = Form(...),
    redirect_url: str = Form(''),
):
    """Create or finish bootstrapping the super admin (email + password).

    Returns ``404`` if this IDP is not available. This endpoint only ever
    succeeds while **no super admin can yet log in with a password** — it is
    a one-time bootstrap step, not general self-service sign-up. If a super
    admin with a password already exists (including one created by a
    request that raced this one — re-checked here, not just by the GET
    form), redirects to the login form instead; every subsequent account
    must be created by a super admin through the existing user-management
    APIs. If the email belongs to an existing user with no ``password_hash``
    — an OAuth-provisioned account, or a super admin backfilled before
    ``User.password_hash`` existed (migration 138) — sign-up sets the
    password on *that* user and claims the account rather than creating a
    new one, granting it the super-admin role too if it doesn't already hold
    it. Redirects back to the sign-up form with an error on a taken email
    (password already set), a too-short password, or a confirm-password
    mismatch. When ``SUPER_ADMIN_EMAILS`` is set, only a listed email may
    complete it.
    """
    provider = await _require_idp_available()
    web_url = get_web_url(request)
    if DEPLOYMENT_MODE == 'cloud':
        return _mode_redirect(web_url, mode='login', redirect_url=redirect_url)
    if await UserStore.has_super_admin_with_password():
        return _form_redirect(
            web_url,
            mode='login',
            error='superadmin_exists',
            redirect_url=redirect_url,
        )
    email_str = email.strip().lower()

    if not _email_permitted(provider, email_str) or (
        SUPER_ADMIN_EMAILS and not is_super_admin_email(email_str)
    ):
        return _form_redirect(
            web_url,
            mode='signup',
            error='email_not_permitted',
            redirect_url=redirect_url,
        )

    if password != confirm_password:
        return _form_redirect(
            web_url,
            mode='signup',
            error='password_mismatch',
            redirect_url=redirect_url,
        )
    if len(password) < MIN_PASSWORD_LENGTH:
        return _form_redirect(
            web_url,
            mode='signup',
            error='password_too_short',
            redirect_url=redirect_url,
        )

    user_id = derive_idp_user_id(email_str)
    existing = await _find_existing_user(provider, email_str)

    if existing is not None and (existing.is_disabled or existing.deletion_pending):
        return RedirectResponse(
            url=f'{web_url}/login?account_disabled=true', status_code=302
        )

    # If the user already has a password, the account is claimed — don't
    # allow overwriting it via sign-up (would be a password-reset bypass).
    # If the user exists but password_hash is NULL (e.g. created via OAuth
    # or provisioned without a password), allow sign-up to set one.
    if existing is not None and existing.password_hash is not None:
        return _form_redirect(
            web_url,
            mode='signup',
            error='email_taken',
            redirect_url=redirect_url,
        )

    hashed = hash_password(password)

    user: User | None
    if existing is not None:
        # Claim an existing passwordless account. This form only ever
        # succeeds while no super admin can log in with a password yet
        # (checked above), so whoever completes it is bootstrapping *the*
        # super admin — grant the role too if the claimed account doesn't
        # already hold it (e.g. a plain OAuth-provisioned account being
        # claimed as the first admin, as opposed to a super admin from
        # migration 138's backfill who already holds it and just needs a
        # password). Idempotent, so always safe to call.
        await _set_password_hash(str(existing.id), hashed)
        user = await UserStore.grant_super_admin(str(existing.id))
        if user is None:
            logger.error('idp:signup_claim_grant_failed', extra={'email': email_str})
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail='Failed to grant super-admin role',
            )
        is_new_user = False
    else:
        # Create a brand-new account.
        user_info = {
            'email': email_str,
            'email_verified': True,
            'preferred_username': email_str,
        }
        try:
            user = await UserStore.create_user(user_id, user_info)
        except UserLimitReachedError:
            return _form_redirect(
                web_url,
                mode='signup',
                error='user_limit_reached',
                redirect_url=redirect_url,
            )
        if user is None:
            logger.error('idp:failed_to_create_user', extra={'email': email_str})
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail='Failed to create user',
            )
        await _set_password_hash(str(user.id), hashed)
        is_new_user = True

    if is_new_user:
        await _record_account_event(request, USER_CREATED, CATEGORY_USER, user)
    if user.role_id is not None and (
        existing is None or existing.role_id != user.role_id
    ):
        # Sign-up only succeeds while no Super Admin has a password, so this
        # account bootstraps the install. Whether the role came from being the
        # first user, from SUPER_ADMIN_EMAILS or from claiming the account, it
        # is recorded, unless the account already held it.
        await _record_account_event(
            request, SUPER_ADMIN_GRANTED, CATEGORY_INSTANCE, user
        )

    return await _complete_idp_login(
        request=request,
        user=user,
        is_new_user=is_new_user,
        email=email_str,
        redirect_url=redirect_url,
        password_set=True,
    )


# ── admin-issued sign-up links (OHE-3510) ───────────────────────────────────
#
# A super admin can mint an expiring link (``POST /api/idp/signup-links``,
# see ``idp_invite_router`` below) that lets its recipient set their own
# password and sign in — without the admin ever choosing or seeing that
# password, and without going through the bootstrap-only
# ``/oauth/idp/signup`` form (which is sealed once a super admin with a
# password exists, see the module docstring). This path carries no
# server-side state of its own: the link *is* the credential, a signed JWT
# (``_create_signup_link_token`` / ``_verify_signup_link_token``) naming the
# target email and expiring after ``SIGNUP_LINK_EXPIRY_HOURS``.
#
# If the named email belongs to an existing account, this resets its
# password (whether or not it already had one) rather than refusing —
# minting the link is itself the admin action that authorizes the reset, and
# it's also this IDP's only password-reset path. A link works once: its
# ``sv`` claim must still match the account's ``_credential_state``, and
# setting the password changes it. The password write is a compare-and-swap
# (``UserStore.set_password_hash_if_unchanged``), so two simultaneous uses of
# one link cannot both succeed. Links minted before ``sv`` existed carry no
# claim and are not checked.
#
# The token also names a ``role``. For an org-scoped role (``member`` /
# ``admin`` / ``owner``), ``_ensure_org_membership`` adds the recipient to
# the token's ``org_id`` with that role once they've set their password —
# a no-op if they're already a member, and never fatal to the
# password-set/login itself (see that function's docstring). For
# ``_SIGNUP_LINK_ROLE_SUPERADMIN`` (never paired with an ``org_id``), the
# recipient is instead granted the instance-level super-admin role via
# ``UserStore.grant_super_admin`` — i.e. a super admin can mint a link that
# creates another super admin, same as ``POST /api/admin/super-admins``
# but self-service for the invitee.


def _invite_form_redirect(web_url: str, *, token: str, error: str) -> RedirectResponse:
    """Redirect back to the invite form with an error, preserving the token."""
    params = {'token': token, 'error': error}
    target = f'{web_url}/oauth/{IDP_INVITE_PATH}?{urlencode(params)}'
    return RedirectResponse(target, status_code=302)


async def signup_link_url_for_invitation(
    request: Request,
    email: str,
    invitation_token: str,
    invitation_expires_at: datetime,
) -> str | None:
    """URL of the set-password form for an organization invitation, or ``None``.

    Bridges the organization invitation flow
    (``server.routes.org_invitations``) into this IDP's onboarding: account
    creation here is admin-only (see the module docstring), so an invitee
    who has no account yet would otherwise be sent to a login form they
    cannot get past. Mints a sign-up link token for the invitation's
    ``email`` that also carries the invitation's own token, so
    ``idp_invite_accept`` accepts the invitation -- org membership with the
    invited role -- once the password is set.

    Returns ``None``, meaning the regular login flow applies, when this IDP
    is not available or ``email`` already belongs to an account: an existing
    user signs in with their password and the frontend accepts the
    invitation, and an invitation link must never double as a password
    reset the way a super-admin-issued link does. The link never outlives the
    invitation (``invitation_expires_at``, naive UTC): past that the invitation
    could no longer be accepted, leaving an account with no membership.
    """
    provider = await _get_integrated_idp_provider()
    if provider is None:
        return None
    email_str = email.strip().lower()
    if not _email_permitted(provider, email_str):
        return None
    if await _find_existing_user(provider, email_str) is not None:
        return None
    remaining = invitation_expires_at - datetime.now(timezone.utc).replace(tzinfo=None)
    if remaining <= timedelta(0):
        return None
    token = _create_signup_link_token(
        email_str,
        invitation_token=invitation_token,
        credential_state=_CREDENTIAL_STATE_NO_ACCOUNT,
        expires_in=min(timedelta(hours=SIGNUP_LINK_EXPIRY_HOURS), remaining),
    )
    return (
        f'{get_web_url(request)}/oauth/{IDP_INVITE_PATH}?{urlencode({"token": token})}'
    )


@idp_router.get(f'/{IDP_INVITE_PATH}')
async def idp_invite_form(
    request: Request,
    token: str,
    error: str = '',
):
    """Serve the set-password form for an admin-issued sign-up link.

    Returns ``404`` if this IDP is not available. Returns ``400`` if the
    token is missing/invalid/expired — there is no form to render without a
    valid token to carry forward, unlike the login/sign-up forms' error
    redirects.
    """
    provider = await _require_idp_available()
    web_url = get_web_url(request)
    try:
        link = _verify_signup_link_token(token)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_ERROR_MESSAGES['link_invalid'],
        )
    # An invitation link whose account already exists is handed over to the
    # regular sign-in by ``idp_invite_accept``, so it still gets its form.
    if (
        link.credential_state is not None
        and link.invitation_token is None
        and _signup_link_already_used(
            link, await _find_existing_user(provider, link.email)
        )
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_ERROR_MESSAGES['link_used'],
        )
    html = _render_invite_form(
        web_url=web_url, token=token, email=link.email, error=error
    )
    return HTMLResponse(content=html)


@idp_router.post(f'/{IDP_INVITE_PATH}')
async def idp_invite_accept(
    request: Request,
    token: str = Form(...),
    password: str = Form(...),
    confirm_password: str = Form(...),
):
    """Verify an admin-issued link, set the password, and log in.

    Returns ``404`` if this IDP is not available, ``400`` if the token is
    missing/invalid/expired. Resolves an existing account by derived id,
    then by email — same resolution order as ``idp_signup`` — and, if one
    is found, **resets its password**, regardless of whether it already had
    one: this is how the link doubles as a password-reset mechanism (e.g.
    for a passwordless account pre-created by provisioning, a previous
    invite that was never completed, or an ordinary existing user who needs
    their password reset by an admin). A genuinely new email instead
    creates a brand-new account via ``UserStore.create_user``, exactly like
    the bootstrap sign-up form, including default-org bootstrap and the TOS
    detour in ``_complete_idp_login``. Whether the recipient ends
    up with an org membership or the instance-level super-admin role
    depends on the token's ``role`` claim, set at mint time by the super
    admin who called ``create_signup_link``: an org-scoped role (with
    ``org_id``) adds the user to that org (see ``_ensure_org_membership``)
    — a no-op if they're already a member — and lands a newly added member
    there when still on their personal workspace, while
    ``_SIGNUP_LINK_ROLE_SUPERADMIN`` instead grants the super-admin role.
    """
    provider = await _require_idp_available()
    web_url = get_web_url(request)
    try:
        link = _verify_signup_link_token(token)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_ERROR_MESSAGES['link_invalid'],
        )
    email_str = link.email

    if not _email_permitted(provider, email_str):
        return _invite_form_redirect(web_url, token=token, error='email_not_permitted')
    if password != confirm_password:
        return _invite_form_redirect(web_url, token=token, error='password_mismatch')
    if len(password) < MIN_PASSWORD_LENGTH:
        return _invite_form_redirect(web_url, token=token, error='password_too_short')

    user_id = derive_idp_user_id(email_str)
    existing = await _find_existing_user(provider, email_str)

    if existing is not None and (existing.is_disabled or existing.deletion_pending):
        return RedirectResponse(
            url=f'{web_url}/login?account_disabled=true', status_code=302
        )

    if link.invitation_token is not None and existing is not None:
        # The account appeared after the invitation link was followed (see
        # ``signup_link_url_for_invitation``): hand over to the regular flow
        # -- sign in with the existing password, then the frontend accepts
        # the invitation -- rather than resetting that password.
        return RedirectResponse(
            url=f'{web_url}/?invitation_token={link.invitation_token}',
            status_code=302,
        )

    if _signup_link_already_used(link, existing):
        logger.warning('idp:signup_link_replayed', extra={'email': email_str})
        return _invite_form_redirect(web_url, token=token, error='link_used')

    hashed = hash_password(password)

    user: User | None
    credential_was_reset = False
    if existing is not None:
        credential_was_reset = existing.password_hash is not None
        if not await _set_password_hash_if_unchanged(
            str(existing.id), hashed, existing.password_hash
        ):
            return _invite_form_redirect(web_url, token=token, error='link_used')
        user = existing
        is_new_user = False
    else:
        user_info = {
            'email': email_str,
            'email_verified': True,
            'preferred_username': email_str,
        }
        try:
            user = await UserStore.create_user(user_id, user_info)
        except UserLimitReachedError:
            return _invite_form_redirect(
                web_url, token=token, error='user_limit_reached'
            )
        if user is None:
            logger.error('idp:invite_failed_to_create_user', extra={'email': email_str})
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail='Failed to create user',
            )
        if not await _set_password_hash_if_unchanged(str(user.id), hashed, None):
            return _invite_form_redirect(web_url, token=token, error='link_used')
        is_new_user = True

    # credential_was_reset distinguishes "reset an existing credential" from
    # "claimed a passwordless account" -- both leave is_new_user False, but
    # only the former is a security-relevant event worth being able to spot
    # in logs (someone else's credential just changed).
    logger.info(
        'idp:signup_link_accepted',
        extra={
            'user_id': str(user.id),
            'is_new_user': is_new_user,
            'credential_was_reset': credential_was_reset,
        },
    )
    if is_new_user:
        await _record_account_event(request, USER_CREATED, CATEGORY_USER, user)

    if link.role == _SIGNUP_LINK_ROLE_SUPERADMIN:
        # Validated at mint time (``create_signup_link``) to never be paired
        # with an ``org_id`` -- granting the instance-level super-admin role
        # is itself the whole point of this branch, not an org membership.
        granted = await UserStore.grant_super_admin(str(user.id))
        if granted is not None and granted.role_id != user.role_id:
            await _record_account_event(
                request, SUPER_ADMIN_GRANTED, CATEGORY_INSTANCE, user
            )
        logger.info(
            'idp:signup_link_granted_super_admin', extra={'user_id': str(user.id)}
        )
    elif link.org_id is not None:
        added = await _ensure_org_membership(link.org_id, user, link.role)
        if added:
            await record_member_joined(request, user, link.org_id, link.role)
        # Land the recipient in the org when still parked on their personal
        # workspace -- the same rule as ``_accept_invitation_for_new_user``.
        if added and user.current_org_id == user.id:
            await UserStore.update_current_org(str(user.id), link.org_id)
            user = await UserStore.get_user_by_id(str(user.id)) or user

    if link.invitation_token is not None:
        user = await _accept_invitation_for_new_user(
            request, user, link.invitation_token
        )

    return await _complete_idp_login(
        request=request,
        user=user,
        is_new_user=is_new_user,
        email=email_str,
        redirect_url='',
        password_set=True,
    )


async def _accept_invitation_for_new_user(
    request: Request, user: User, invitation_token: str
) -> User:
    """Accept the organization invitation a sign-up link was minted from.

    Mirrors the invitation step of the Keycloak callback
    (``server.routes.auth``): membership with the invited role, and the user
    lands in that org when still parked on their personal workspace -- the
    same rule as ``OrgInvitationService.accept_pending_invitations_for_user``.
    Never raises: the account and its password already exist by now, so a
    revoked or expired invitation only costs the membership, which is
    logged, not the login.
    """
    try:
        invitation = await OrgInvitationService.accept_invitation(
            invitation_token, user.id
        )
        await record_invitation_accepted(
            request, str(user.id), invitation, signing_in=user
        )
        if user.current_org_id == user.id:
            await UserStore.update_current_org(str(user.id), invitation.org_id)
            user = await UserStore.get_user_by_id(str(user.id)) or user
    except (
        EmailMismatchError,
        InvitationExpiredError,
        InvitationInvalidError,
        UserAlreadyMemberError,
    ) as exc:
        logger.warning(
            'idp:invitation_not_accepted',
            extra={'user_id': str(user.id), 'error': str(exc)},
        )
    except Exception:
        logger.exception(
            'idp:invitation_accept_failed',
            extra={'user_id': str(user.id)},
            stack_info=True,
        )
    return user


async def _ensure_org_membership(org_id: uuid.UUID, user: User, role_name: str) -> bool:
    """Add ``user`` to ``org_id`` with ``role_name``, if not already a member.

    A no-op if the user is already a member — "no change" is the whole
    point of checking first, both to honor that contract and because
    ``OrgMemberStore.add_user_to_org`` would otherwise raise on the
    duplicate (org_id, user_id) primary key. Never raises: a failure here
    (missing org, missing ``role_name`` role, LiteLLM integration error) is
    logged and swallowed rather than blocking the password-set/login that
    already succeeded — the org add is a bonus on top of that, not a
    precondition for it. Returns ``True`` only when this call added the
    membership; ``False`` when the user was already a member or the add
    failed.
    """
    existing_member = await OrgMemberStore.get_org_member(org_id, user.id)
    if existing_member is not None:
        return False

    org = await OrgStore.get_org_by_id(org_id)
    if org is None:
        logger.warning(
            'idp:signup_link_org_not_found',
            extra={'org_id': str(org_id), 'user_id': str(user.id)},
        )
        return False

    role = await RoleStore.get_role_by_name(role_name)
    if role is None:
        logger.error('idp:signup_link_role_missing', extra={'role_name': role_name})
        return False

    try:
        settings = await OrgService.create_litellm_integration(org_id, str(user.id))
        llm_api_key_secret = getattr(
            agent_llm(settings.agent_settings), 'api_key', None
        )
        llm_api_key = (
            llm_api_key_secret.get_secret_value() if llm_api_key_secret else ''  # type: ignore[union-attr]
        )
        await OrgMemberStore.add_user_to_org(
            org_id=org_id,
            user_id=user.id,
            role_id=role.id,
            llm_api_key=llm_api_key,
            status='active',
            agent_settings_diff={},
            conversation_settings_diff={},
        )
    except Exception:
        logger.exception(
            'idp:signup_link_add_to_org_failed',
            extra={'org_id': str(org_id), 'user_id': str(user.id)},
        )
        return False

    logger.info(
        'idp:signup_link_added_to_org',
        extra={'org_id': str(org_id), 'user_id': str(user.id)},
    )
    return True


class CreateSignupLinkRequest(BaseModel):
    """Body for ``POST /api/idp/signup-links``.

    ``role`` is one of the org-scoped roles (``member`` / ``admin`` /
    ``owner``) or the instance-level ``superadmin``. An org-scoped role
    requires ``org_id`` (the recipient is added to that org with it);
    ``superadmin`` instead grants the minting caller's own instance-level
    role and must not be combined with ``org_id`` -- both are enforced by
    ``create_signup_link`` below, not by this model, since the valid
    combination depends on which role was chosen.
    """

    email: EmailStr
    org_id: uuid.UUID | None = None
    role: str = ROLE_MEMBER

    @field_validator('role')
    @classmethod
    def _validate_role(cls, value: str) -> str:
        if value not in _SIGNUP_LINK_ROLES:
            raise ValueError(
                f'role must be one of {sorted(_SIGNUP_LINK_ROLES)!r}, got {value!r}'
            )
        return value


class SignupLinkResponse(BaseModel):
    """Result of minting an admin-issued sign-up link."""

    url: str
    expires_at: datetime
    role: str


class CreatePasswordUserRequest(BaseModel):
    """Body for ``POST /api/idp/password-users``."""

    email: EmailStr
    password: str = Field(..., min_length=MIN_PASSWORD_LENGTH, max_length=256)
    reset: bool = False


class PasswordUserResponse(BaseModel):
    """Result of creating or updating an integrated-IDP password user."""

    email: str
    user_id: str
    created: bool


def _idp_invite_router() -> APIRouter:
    """Router for the super-admin sign-up-link minting endpoint."""
    router = APIRouter(prefix='/api/idp', tags=['IDP'])

    @router.post(
        '/signup-links',
        response_model=SignupLinkResponse,
        status_code=status.HTTP_201_CREATED,
    )
    async def create_signup_link(
        request: Request,
        body: CreateSignupLinkRequest,
        user_id: str | None = Depends(get_user_id),
    ) -> SignupLinkResponse:
        # Availability (404) is checked before authentication/permission so
        # the feature's existence leaks no information when disabled --
        # same ordering as the self-service password endpoints above.
        provider = await _require_idp_available()
        if not user_id:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail='Not authenticated',
            )
        await authorize_permission(request, user_id, Permission.CREATE_SIGNUP_LINK)

        if body.role == _SIGNUP_LINK_ROLE_SUPERADMIN:
            if body.org_id is not None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='A super-admin sign-up link cannot be scoped to an organization',
                )
        elif body.role in (ROLE_ADMIN, ROLE_OWNER) and body.org_id is None:
            # ``member`` stays valid without an ``org_id`` -- the pre-existing
            # behavior of a link that only creates/resets the account with no
            # org added. ``admin``/``owner`` are meaningless without an org to
            # hold that elevated role in, so they require one explicitly.
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"org_id is required when role is '{body.role}'",
            )

        if body.org_id is not None:
            org = await OrgStore.get_org_by_id(body.org_id)
            if org is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail='Organization not found',
                )

        email_str = body.email.strip().lower()
        existing = await _find_existing_user(provider, email_str)
        # A link for an existing account only resets its password, so only a
        # link for a new email needs a free seat.
        if existing is None:
            try:
                await check_can_add_user()
            except UserLimitReachedError as e:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN, detail=str(e)
                ) from e
        token = _create_signup_link_token(
            email_str,
            org_id=body.org_id,
            role=body.role,
            credential_state=_credential_state(existing),
        )
        expires_at = datetime.now(timezone.utc) + timedelta(
            hours=SIGNUP_LINK_EXPIRY_HOURS
        )
        web_url = get_web_url(request)
        url = f'{web_url}/oauth/{IDP_INVITE_PATH}?{urlencode({"token": token})}'
        await _record_signup_link_minted(email_str)

        # The link is a credential: the event never holds its URL or token.
        await record_audit_event(
            request,
            user_id=user_id,
            org_id=body.org_id,
            action=USER_SIGNUP_LINK_CREATED,
            category=CATEGORY_USER,
            target_type=TARGET_SIGNUP_LINK,
            target_id=None,
            target_name=email_str,
            changes=[
                {'field': 'role', 'old': None, 'new': body.role},
                {'field': 'expires_at', 'old': None, 'new': expires_at.isoformat()},
            ],
        )
        logger.info(
            'idp:signup_link_created',
            extra={
                'caller_user_id': user_id,
                'email': email_str,
                'org_id': str(body.org_id) if body.org_id else None,
                'role': body.role,
            },
        )
        return SignupLinkResponse(url=url, expires_at=expires_at, role=body.role)

    @router.post(
        '/password-users',
        response_model=PasswordUserResponse,
        status_code=status.HTTP_201_CREATED,
        dependencies=[Depends(reject_service_account)],
    )
    async def create_password_user(
        request: Request,
        response: Response,
        body: CreatePasswordUserRequest,
        user_id: str | None = Depends(get_user_id),
    ) -> PasswordUserResponse:
        provider = await _require_idp_available()
        if not user_id:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail='Not authenticated',
            )
        await authorize_permission(request, user_id, Permission.CREATE_SIGNUP_LINK)

        email_str = body.email.strip().lower()
        if not _email_permitted(provider, email_str):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='Password login is not available for this email address.',
            )

        try:
            result = await create_or_update_integrated_idp_password_user(
                provider=provider,
                email=email_str,
                password=body.password,
                reset_existing=body.reset,
            )
        except UserLimitReachedError as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
            ) from exc
        except IntegratedIdpUserConflictError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    'A user with this email already exists. Set reset=true to '
                    'replace the existing integrated password.'
                ),
            ) from exc
        except IntegratedIdpUserDisabledError as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail='Cannot set a password for a disabled account.',
            ) from exc

        if not result.created:
            response.status_code = status.HTTP_200_OK
        action, category = (
            (USER_CREATED, CATEGORY_USER)
            if result.created
            else (AUTH_PASSWORD_SET, CATEGORY_AUTH)
        )
        await _record_account_event(
            request, action, category, result.user, actor_id=user_id
        )
        logger.info(
            'idp:integrated_user_saved',
            extra={
                'caller_user_id': user_id,
                'target_user_id': str(result.user.id),
                'email': email_str,
                'integrated_idp_user_created': result.created,
                'credential_was_reset': result.credential_was_reset,
            },
        )
        return PasswordUserResponse(
            email=email_str, user_id=str(result.user.id), created=result.created
        )

    return router


idp_invite_router = _idp_invite_router()


# ── shared post-authentication steps (mirrors the real OAuth v2 callback) ──


async def _complete_idp_login(
    *,
    request: Request,
    user: User,
    is_new_user: bool,
    email: str,
    redirect_url: str,
    password_set: bool = False,
) -> RedirectResponse:
    """Finish a successful dev IDP login/sign-up: TOS, org, analytics, cookie.

    Shared by ``idp_login`` (existing account) and ``idp_signup``
    (brand-new account) so both end up with identical post-auth behavior.
    Pass ``password_set`` when the request also set the user's password: the
    audit log records that here, once the user's organization is final.
    """
    if user.is_disabled or user.deletion_pending:
        return RedirectResponse(
            url=f'{get_web_url(request)}/login?account_disabled=true', status_code=302
        )
    provider = await _get_integrated_idp_provider()
    if provider is None:
        # Should not happen -- every route reaching here already passed
        # ``_require_idp_available()`` -- but fail the same way if the row
        # disappeared between that check and this one.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='Password login is not available',
        )

    await UserStore.grant_super_admin_if_listed(user)

    user_id = str(user.id)
    has_accepted_tos = has_accepted_current_tos(user.accepted_tos)

    link_store = AuthProviderUserStore()
    if await link_store.get(provider.id, email) is None:
        await link_store.link(
            oauth_provider_id=provider.id,
            user_id=user.id,
            external_subject_id=email,
            external_email=email,
        )

    await UserStore.record_login(user_id)

    # Apply default org bootstrap for new users (mirrors the Keycloak callback).
    if is_new_user:
        try:
            (
                user,
                default_org,
                outcome,
            ) = await DefaultOrgBootstrapService.apply_for_user(user, is_new_user=True)
            if default_org and outcome is not MembershipOutcome.UNCHANGED:
                await record_default_org_change(
                    request,
                    user,
                    default_org,
                    created=outcome is MembershipOutcome.CREATED,
                )
        except Exception:
            logger.exception(
                'idp:default_org_bootstrap_failed',
                extra={'user_id': user_id},
                stack_info=True,
            )

    # Best-effort analytics identify — never block login on analytics.
    try:
        await _track_idp_login(user_id, email)
    except Exception:
        logger.exception('idp:analytics_failed', stack_info=True)

    web_url = get_web_url(request)
    final_redirect_url = redirect_url or '/'

    if has_accepted_tos:
        from server.routes.auth import _get_post_auth_redirect

        # Same destination rules as the Keycloak callbacks: the first Super
        # Admin's install wizard, then the requested page.
        final_redirect_url = await _get_post_auth_redirect(
            user_id, final_redirect_url, web_url
        )
    else:
        # Mirror oauth_v2_callback / saml_acs: detour through the TOS page
        # when it hasn't been accepted yet. Install-wizard
        # redirects are deferred to ``/api/accept_tos`` (via
        # ``_get_post_auth_redirect``), which only runs once TOS is
        # actually accepted.
        encoded_redirect_url = quote(final_redirect_url, safe='')
        final_redirect_url = f'{web_url}/accept-tos?redirect_url={encoded_redirect_url}'

    response = RedirectResponse(final_redirect_url, status_code=302)

    _set_idp_cookie(
        request=request,
        response=response,
        user_id=user_id,
        accepted_tos=has_accepted_tos,
        secure=web_url.startswith('https'),
        idp_provider_id=provider.id,
    )

    logger.info(
        'idp:user_logged_in',
        extra={'user_id': user_id, 'is_new_user': is_new_user},
    )
    if password_set:
        await record_auth_event(request, AUTH_PASSWORD_SET, user, signing_in=True)
    await record_auth_event(
        request, AUTH_LOGIN_SUCCEEDED, user, signing_in=True, provider=provider.title
    )
    return response


# ── status endpoint (for config injection) ─────────────────────────────────


def _idp_status_router() -> APIRouter:
    """Create a separate router for the status endpoint at /api/idp/status."""
    router = APIRouter(prefix='/api/idp', tags=['IDP'])

    @router.get('/status')
    async def idp_status() -> JSONResponse:
        enabled = await is_idp_available()
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={'enabled': enabled},
        )

    return router


idp_status_router = _idp_status_router()


# ── self-service password set/change (for already-authenticated users) ─────
#
# Distinct from the sign-up/login forms above: those are unauthenticated and
# only ever create/claim *the* super admin as a one-time bootstrap step. These
# two endpoints let any already-logged-in user set a password where they have
# none yet, or change the one they have — independent of how they originally
# authenticated (dev IDP sign-up, a real OAuth/OIDC IDP, or an admin-issued
# invite link). They live under the same ``/api/idp`` prefix as the status
# endpoint (JSON APIs, not the HTML form flow under ``/oauth``), and are
# equally gated by the integrated-IDP row's existence — see
# ``_require_idp_available``.


class SetPasswordRequest(BaseModel):
    """Body for ``POST /api/idp/password``.

    ``current_password`` is required only when the user already has one set
    (checked server-side against ``User.password_hash``) — callers can't
    determine this themselves without ``GET /api/idp/password`` first, but
    the server re-validates regardless of what the client believes.
    """

    current_password: str | None = None
    new_password: str
    confirm_password: str


def _idp_password_router() -> APIRouter:
    """Router for the authenticated has-password/set-password endpoints."""
    router = APIRouter(prefix='/api/idp', tags=['IDP'])

    @router.get('/password')
    async def idp_has_password(
        user_id: str | None = Depends(get_user_id),
    ) -> JSONResponse:
        await _require_idp_available()
        if not user_id:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail='Not authenticated',
            )
        user = await UserStore.get_user_by_id(user_id)
        has_password = bool(user and user.password_hash)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={'has_password': has_password},
        )

    @router.post('/password', dependencies=[Depends(reject_service_account)])
    async def idp_set_password(
        request: Request,
        body: SetPasswordRequest,
        user_id: str | None = Depends(get_user_id),
    ) -> JSONResponse:
        await _require_idp_available()
        if not user_id:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail='Not authenticated',
            )

        # Throttles guessing of the current password; keyed by user_id since
        # the caller is already authenticated.
        await check_rate_limit_by_user_id(
            request=request,
            key_prefix='idp_set_password',
            user_id=user_id,
            user_rate_limit_seconds=RATE_LIMIT_SET_PASSWORD_USER_SECONDS,
            ip_rate_limit_seconds=RATE_LIMIT_SET_PASSWORD_IP_SECONDS,
        )

        if body.new_password != body.confirm_password:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail='New password and confirmation do not match',
            )
        if len(body.new_password) < MIN_PASSWORD_LENGTH:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f'Password must be at least {MIN_PASSWORD_LENGTH} characters long',
            )

        user = await UserStore.get_user_by_id(user_id)
        if user is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail='User not found'
            )

        if user.password_hash:
            if not body.current_password or not verify_password(
                body.current_password, user.password_hash
            ):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='Current password is incorrect',
                )

        await _set_password_hash(user_id, hash_password(body.new_password))

        logger.info('idp:password_set', extra={'user_id': user_id})
        await record_auth_event(request, AUTH_PASSWORD_SET, user)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={'message': 'Password updated'},
        )

    return router


idp_password_router = _idp_password_router()


# ── helpers ────────────────────────────────────────────────────────────────


def _set_idp_cookie(
    request: Request,
    response: RedirectResponse,
    user_id: str,
    accepted_tos: bool,
    secure: bool,
    idp_provider_id: int,
) -> None:
    """Set the ``openhands_auth`` JWT cookie for a dev IDP session.

    Mirrors ``_set_oauth_v2_cookie`` from ``oauth_v2.py`` but with no IDP
    token expiry (the integrated IDP has no external token to refresh).
    ``idp_provider_id`` is still baked in (the integrated IDP's real
    ``auth_providers.id``, resolved by the caller) so IDP-token refresh can
    identify this session the same uniform way as a real external IDP.
    """
    from server.auth.oauth_v2_refresh import COOKIE_MAX_AGE_CAP_SECONDS

    max_age_seconds = COOKIE_MAX_AGE_CAP_SECONDS
    payload = create_oauth_v2_cookie_payload(
        user_id,
        access_token_expires_at=None,
        accepted_tos=accepted_tos,
        idp_provider_id=idp_provider_id,
    )
    signed = sign_oauth_v2_cookie(payload, max_age_seconds)
    response.set_cookie(
        key=OAUTH_V2_COOKIE_NAME,
        value=signed,
        max_age=max_age_seconds,
        domain=get_cookie_domain(),
        secure=secure,
        httponly=True,
        samesite=get_cookie_samesite(),
    )


async def _set_password_hash(user_id: str, password_hash: str) -> None:
    """Persist the Argon2id hash of a dev IDP account's password."""
    await UserStore.set_password_hash(user_id, password_hash)


async def _set_password_hash_if_unchanged(
    user_id: str, password_hash: str, expected_hash: str | None
) -> bool:
    """``_set_password_hash`` that does nothing if the hash was changed meanwhile."""
    return await UserStore.set_password_hash_if_unchanged(
        user_id, password_hash, expected_hash
    )


async def _record_signup_link_minted(email: str) -> None:
    """Note on ``instance_settings`` that an admin invited someone by link.

    The setup guide's "Invite users" step reads it (``_guide_steps``). A link
    for an address that already has an account resets a password rather than
    inviting anyone, so it is not recorded. Best effort: this bookkeeping never
    fails the mint, and without a row (``ENABLE_SUPER_ADMIN`` off, or an
    instance older than the wizard) there is nothing to update.
    """
    from sqlalchemy import update

    from storage.database import a_session_maker
    from storage.instance_settings import InstanceSettings

    try:
        if await UserStore.get_user_by_email(email) is not None:
            return
        async with a_session_maker() as session:
            await session.execute(
                update(InstanceSettings)
                .where(InstanceSettings.id == 1)
                .values(signup_link_minted_at=datetime.now(timezone.utc))
            )
            await session.commit()
    except Exception:
        logger.exception('idp:signup_link_guide_stamp_failed', extra={'email': email})


async def _track_idp_login(user_id: str, email: str) -> None:
    """Best-effort analytics identify for dev IDP login."""
    from openhands.analytics import get_analytics_service

    analytics = get_analytics_service()
    if not analytics:
        return

    from openhands.analytics.analytics_context import AnalyticsContext

    ctx = AnalyticsContext(
        user_id=user_id,
        consented=True,
        org_id=None,
        user=None,
    )
    analytics.identify_user(
        ctx=ctx,
        email=email,
        org_name=None,
        idp='idp',
        orgs=[],
    )
    analytics.track_user_logged_in(ctx=ctx, idp='idp')
