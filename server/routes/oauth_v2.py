"""Phase 1 OAuth v2 callback routes — additive, not yet the default login path.

New endpoints:

- ``GET /oauth/{provider_id}/login`` — start an OAuth flow at a configured
  provider, encoding an encrypted state blob that carries the redirect URL and
  flow mode (``login`` or ``link``).
- ``GET /oauth/{provider_id}/callback`` — provider redirect target; exchanges
  the code for tokens, persists them via the new stores, and (for login) sets
  the new small JWT cookie.
- ``POST /oauth/{provider_id}/link`` — link a git provider to the signed-in
  user (must be authenticated).
- ``DELETE /oauth/{provider_id}`` — unlink a provider from the signed-in user.

These routes are registered but do NOT replace the Keycloak login flow yet
(Phase 2 dual-cookie middleware switches new logins over).

Non-OAuth2 ``kind``s hijack ``/login``/``/callback`` by provider kind rather
than getting their own top-level entry point, so every IDP row -- regardless
of protocol -- stays reachable the same uniform way (``/oauth/{id}/login``,
and the kind-agnostic ``/oauth/idp-login`` convenience redirect). The
integrated password IDP (``server.routes.idp``) was first; SAML
(``server.routes.saml``) follows the same pattern -- ``/login`` redirects to
the SAML router's own SP-initiated endpoint, and ``/callback`` 404s since
SAML's ACS is a POST, handled there instead. Identity resolution and the
``openhands_auth`` cookie (``server.auth.provider_identity``) are shared
across every kind; only the handshake used to reach that shared cookie-minting
step differs.
"""

from __future__ import annotations

import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Literal
from urllib.parse import quote, unquote, urlencode

import httpx
import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel

from openhands.app_server.integrations.service_types import ProviderType
from openhands.app_server.secrets.secrets_models import Secrets
from openhands.app_server.user_auth import (
    get_secrets,
    get_user_id,
    reject_service_account,
)
from openhands.app_server.utils.http_session import httpx_verify_option
from openhands.app_server.utils.logger import openhands_logger as logger
from server.auth.constants import is_oauth_v2_login_enabled
from server.auth.git_token_check import (
    GitTokenCheckStatus,
    check_git_provider_token,
)
from server.auth.gitlab_sync import schedule_gitlab_repo_sync
from server.auth.oauth_v2_refresh import get_provider_host
from server.auth.provider_identity import (
    add_user_to_mapped_orgs as _add_user_to_mapped_orgs,
)
from server.auth.provider_identity import (
    asserted_groups as _asserted_groups,
)
from server.auth.provider_identity import (
    decrypt_state as _decrypt_state,
)
from server.auth.provider_identity import (
    encrypt_state as _encrypt_state,
)
from server.auth.provider_identity import (
    get_provider_or_404 as _get_provider,
)
from server.auth.provider_identity import (
    map_oauth_claims,
)
from server.auth.provider_identity import (
    require_enabled_provider as _require_enabled_provider,
)
from server.auth.provider_identity import (
    resolve_or_create_user as _resolve_or_create_user,
)
from server.auth.provider_identity import (
    set_oauth_v2_cookie as _set_oauth_v2_cookie,
)
from server.auth.saas_user_auth import _idp_token_host
from server.auth.terms_of_service import has_accepted_current_tos
from server.auth.token_manager import TokenManager
from server.constants import ROLE_MEMBER
from server.licensing.limits import UserLimitReachedError
from server.services.audit_service import (
    AUTH_LOGIN_SUCCEEDED,
    record_auth_event,
    record_member_joined,
    record_sign_in_refused,
)
from server.services.automation_event_service import invalidate_user_id_cache
from server.utils.url_utils import get_web_url
from storage.auth_provider import AuthProvider
from storage.auth_provider_details import (
    GIT_PROVIDER_TYPES,
    OAuthProviderDetails,
    PasswordProviderDetails,
    SamlProviderDetails,
)
from storage.auth_provider_store import AuthProviderStore
from storage.auth_provider_user_store import AuthProviderUserStore
from storage.oauth_token import OAuthToken
from storage.oauth_token_store import OAuthTokenStore
from storage.user_store import UserStore

# HTTP timeout for external OAuth/token endpoint calls.
OAUTH_HTTP_TIMEOUT = 15.0

BITBUCKET_DC_REST_API = '/rest/api/1.0'

# Binds a link flow's state to the browser that started it.
LINK_NONCE_COOKIE = 'openhands_oauth_link_nonce'
LINK_STATE_TTL_SECONDS = 600
# Outlives the state, so a late callback still carries the cookie and gets
# "expired" instead of "not started by this browser".
LINK_NONCE_COOKIE_MAX_AGE = LINK_STATE_TTL_SECONDS + 60

oauth_v2_router = APIRouter(prefix='/oauth', tags=['OAuth v2'])


class OAuthState(BaseModel):
    """The encrypted OAuth state payload."""

    redirect_url: str = ''
    mode: Literal['login', 'link'] = 'login'
    # Set on the link flow's return leg so the callback knows which user is
    # linking. Absent on login flows.
    user_id: str | None = None
    nonce: str = ''
    issued_at: float = 0.0


# ── helpers ──────────────────────────────────────────────────────────────


def _require_oauth_provider(provider: AuthProvider) -> None:
    """404 unless ``provider`` is generic OAuth2.

    Fails closed for any provider kind without a dedicated branch before the
    call, so a newly added kind can't fall through into the OAuth2 flow.
    """
    if not isinstance(provider.details, OAuthProviderDetails):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f'Provider {provider.id} does not support OAuth2 login',
        )


def _oauth_details(provider: AuthProvider) -> OAuthProviderDetails:
    """Narrow ``provider.details`` to ``OAuthProviderDetails``.

    Every caller of this helper runs after ``oauth_v2_login`` /
    ``oauth_v2_callback`` / ``oauth_v2_link`` have excluded non-OAuth2 rows (see
    ``_require_oauth_provider``), so this should never actually mismatch -- the
    assertion documents that invariant instead of silently reaching into the
    wrong subclass's fields.
    """
    assert isinstance(provider.details, OAuthProviderDetails)
    return provider.details


async def _exchange_code(provider: AuthProvider, code: str, redirect_uri: str) -> dict:
    """Exchange an authorization code for a token response dict."""
    details = _oauth_details(provider)
    token_url = details.token_url
    if not token_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'Provider {provider.id} has no token_url',
        )
    payload = {
        'grant_type': 'authorization_code',
        'code': code,
        'redirect_uri': redirect_uri,
        'client_id': details.client_id,
    }
    client_secret = (
        details.client_secret.get_secret_value() if details.client_secret else None
    )
    if client_secret:
        payload['client_secret'] = client_secret
    async with httpx.AsyncClient(
        verify=httpx_verify_option(), timeout=OAUTH_HTTP_TIMEOUT
    ) as client:
        response = await client.post(
            token_url,
            data=payload,
            headers={'Accept': 'application/json'},
        )
        if response.status_code >= 400:
            logger.warning(
                'oauth_v2 token exchange failed provider=%s status=%s body=%s',
                provider.id,
                response.status_code,
                response.text,
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail='Token exchange failed at the provider',
            )
        # Some providers return url-encoded form bodies.
        content_type = response.headers.get('content-type', '')
        if 'application/json' in content_type:
            return response.json()
        from urllib.parse import parse_qs

        parsed = parse_qs(response.text)
        return {k: v[0] for k, v in parsed.items()}


def _parse_token_response(
    token_data: dict,
) -> tuple[str, str | None, datetime | None, datetime | None]:
    """Normalize a provider token response.

    Returns (access_token, refresh_token, access_expires_at, refresh_expires_at).
    ``None`` expiry means "never expires".
    """
    access_token = str(token_data['access_token'])
    refresh_token = token_data.get('refresh_token')
    refresh_token = str(refresh_token) if refresh_token else None

    now = datetime.now(timezone.utc)
    access_expires_at: datetime | None = None
    refresh_expires_at: datetime | None = None
    if 'expires_in' in token_data:
        try:
            access_expires_at = now + timedelta(seconds=int(token_data['expires_in']))
        except (TypeError, ValueError):
            pass
    for key in ('refresh_token_expires_in', 'refresh_expires_in'):
        if key in token_data:
            try:
                refresh_expires_at = now + timedelta(seconds=int(token_data[key]))
            except (TypeError, ValueError):
                pass
            break
    return access_token, refresh_token, access_expires_at, refresh_expires_at


def _id_token_claims(provider: AuthProvider, id_token: str) -> dict:
    """Read the claims of an ID token received from the provider's token endpoint."""
    details = _oauth_details(provider)
    try:
        # OIDC Core 3.1.3.7 lets the TLS connection to the token endpoint stand
        # in for the signature check; audience and expiry are still enforced.
        return jwt.decode(
            id_token,
            options={
                'verify_signature': False,
                'verify_aud': True,
                'verify_exp': True,
                'require': ['sub', 'aud', 'exp'],
            },
            audience=details.client_id,
            leeway=details.permitted_drift_seconds,
        )
    except jwt.InvalidTokenError as exc:
        logger.warning(
            'oauth_v2 id_token rejected provider=%s error=%s', provider.id, exc
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail='Provider returned an invalid id_token',
        ) from exc


async def _get_claims(
    provider: AuthProvider, token_data: dict, access_token: str
) -> dict:
    """The provider's claims about the user, from the userinfo endpoint, or
    from the ID token without one."""
    if _oauth_details(provider).userinfo_url:
        return await _fetch_userinfo(provider, access_token)
    id_token = token_data.get('id_token')
    if not id_token:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'Provider {provider.id} has no userinfo_url and returned no id_token',
        )
    return _id_token_claims(provider, str(id_token))


async def _get_userinfo(
    provider: AuthProvider, token_data: dict, access_token: str
) -> dict:
    """Identity claims (see ``map_oauth_claims``) from the userinfo endpoint,
    or from the ID token without one."""
    claims = await _get_claims(provider, token_data, access_token)
    return map_oauth_claims(claims, _oauth_details(provider).attribute_mapping)


async def _fetch_userinfo(provider: AuthProvider, access_token: str) -> dict:
    """Call the provider userinfo endpoint with the access token."""
    details = _oauth_details(provider)
    if not details.userinfo_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'Provider {provider.id} has no userinfo_url',
        )
    async with httpx.AsyncClient(
        verify=httpx_verify_option(), timeout=OAUTH_HTTP_TIMEOUT
    ) as client:
        if details.provider_type == ProviderType.BITBUCKET_DATA_CENTER:
            return await _fetch_bitbucket_dc_userinfo(
                client, provider, details.userinfo_url, access_token
            )
        if details.provider_type == ProviderType.BITBUCKET:
            return await _fetch_bitbucket_userinfo(
                client, provider, details.userinfo_url, access_token
            )
        response = await _userinfo_get(
            client, provider, details.userinfo_url, access_token
        )
        return response.json()


async def _userinfo_get(
    client: httpx.AsyncClient,
    provider: AuthProvider,
    url: str,
    access_token: str,
    params: dict | None = None,
) -> httpx.Response:
    response = await client.get(
        url,
        params=params,
        headers={
            'Authorization': f'Bearer {access_token}',
            'Accept': 'application/json',
        },
    )
    if response.status_code >= 400:
        logger.warning(
            'oauth_v2 userinfo failed provider=%s url=%s status=%s',
            provider.id,
            url,
            response.status_code,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail='Userinfo lookup failed at the provider',
        )
    return response


async def _fetch_bitbucket_userinfo(
    client: httpx.AsyncClient,
    provider: AuthProvider,
    userinfo_url: str,
    access_token: str,
) -> dict:
    """Bitbucket Cloud's ``/2.0/user`` has neither an ``id``/``sub`` nor the
    email; the email comes from the sibling ``/2.0/user/emails``."""
    user = (await _userinfo_get(client, provider, userinfo_url, access_token)).json()
    emails_response = await _userinfo_get(
        client, provider, f'{userinfo_url.rstrip("/")}/emails', access_token
    )
    email = next(
        (
            entry.get('email')
            for entry in emails_response.json().get('values', [])
            if entry.get('is_primary') and entry.get('is_confirmed')
        ),
        None,
    )
    return {
        **user,
        'sub': user.get('account_id'),
        'email': email,
        'email_verified': email is not None,
    }


async def _fetch_bitbucket_dc_userinfo(
    client: httpx.AsyncClient,
    provider: AuthProvider,
    userinfo_url: str,
    access_token: str,
) -> dict:
    """Bitbucket Data Center has no "current user" resource and issues no
    id_token. The token's user is named only by the ``X-AUSERNAME`` /
    ``X-AUSERID`` headers of an authenticated response, and the profile must
    be searched for under ``/users``. ``userinfo_url`` only locates the REST
    API, so rows seeded with the nonexistent ``/users/current`` still work.
    """
    server_url, found, _ = userinfo_url.partition(BITBUCKET_DC_REST_API)
    if not found:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f'Provider {provider.id} userinfo_url must be under '
                f'{BITBUCKET_DC_REST_API}'
            ),
        )
    api_url = server_url + BITBUCKET_DC_REST_API

    response = await _userinfo_get(
        client, provider, f'{api_url}/application-properties', access_token
    )
    # URL-encoded for usernames such as ``first.last@example.com``.
    username = unquote(response.headers.get('X-AUSERNAME', ''))
    user_id = response.headers.get('X-AUSERID')
    if not username:
        logger.warning(
            'oauth_v2 bitbucket_dc userinfo: no X-AUSERNAME provider=%s', provider.id
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail='Userinfo lookup failed at the provider',
        )

    # ``filter`` is a substring match on username, display name and email, so
    # the token's user must be picked out exactly -- by id when the server
    # sent one.
    params: dict = {'filter': username, 'limit': 100}
    while True:
        page = (
            await _userinfo_get(
                client, provider, f'{api_url}/users', access_token, params
            )
        ).json()
        for user in page.get('values', []):
            if (
                str(user.get('id')) == user_id
                if user_id
                else str(user.get('name', '')).casefold() == username.casefold()
            ):
                return {
                    **user,
                    'sub': str(user['id']),
                    'email': user.get('emailAddress'),
                }
        next_start = page.get('nextPageStart')
        if page.get('isLastPage', True) or next_start is None:
            break
        params = {**params, 'start': next_start}

    logger.warning(
        'oauth_v2 bitbucket_dc userinfo: user not found provider=%s username=%s',
        provider.id,
        username,
    )
    raise HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail='Userinfo lookup failed at the provider',
    )


def _epoch_to_datetime(expires_at: int | str | None) -> datetime | None:
    """Convert a broker-response epoch timestamp to a tz-aware datetime.

    ``get_idp_tokens_from_keycloak`` uses ``0`` for "never expires" (no
    ``0`` epoch-second sentinel is otherwise reachable); the rest of
    oauth_v2 uses ``None`` for the same thing -- see ``_parse_token_response``.
    """
    if not expires_at:
        return None
    return datetime.fromtimestamp(int(expires_at), tz=timezone.utc)


async def _store_legacy_keycloak_git_token(
    git_provider_id: int,
    user_id: uuid.UUID,
    keycloak_access_token: str,
) -> AuthProvider | None:
    """Fetch the real token of git provider ``git_provider_id`` via Keycloak's
    identity-brokering endpoint and store it under that row.

    Returns the git-provider row the token was stored under, or ``None`` if it
    was not stored; callers that cannot tolerate a miss (the link flow) act on
    it.

    Called after a successful OAuth2 exchange against a login row with
    ``OAuthProviderDetails.legacy_keycloak_git_provider_id`` set: that row's own
    ``token_url`` is Keycloak's, so the pair ``_exchange_code`` just
    returned is a Keycloak access/refresh token, never the git provider's
    real one -- Keycloak does not embed the upstream IdP's token in its own
    OIDC response, it only exposes it via this separate endpoint.

    Best-effort: any failure here is logged and swallowed rather than
    failing the login/link itself, which already completed successfully
    with the (perfectly valid, for its own purpose) Keycloak token pair
    persisted under the login row -- a transient broker/network error
    should not lock the user out of the app, only leave git-provider repo
    access unavailable until the next login (or a manual link in
    Settings > Integrations).
    """
    git_provider = await AuthProviderStore().get_by_id(git_provider_id)
    if git_provider is None or not isinstance(
        git_provider.details, OAuthProviderDetails
    ):
        # Should not happen in practice -- migration 231 points every seeded
        # legacy-Keycloak login row at its git-provider row -- but an admin
        # could have deleted that row since.
        logger.warning(
            'oauth_v2_legacy_keycloak_no_git_provider_row',
            extra={'git_provider_id': git_provider_id},
        )
        return None
    provider_type = git_provider.details.provider_type

    try:
        data = await TokenManager().get_idp_tokens_from_keycloak(
            keycloak_access_token, provider_type
        )
    except Exception:
        logger.exception(
            'oauth_v2_legacy_keycloak_broker_fetch_failed',
            extra={'provider_type': provider_type.value},
        )
        return None
    if not data:
        # The broker reported no association for this IdP (e.g. the user
        # was created by some other means and never actually went through
        # Keycloak's GitHub/GitLab/Bitbucket federation).
        logger.info(
            'oauth_v2_legacy_keycloak_no_broker_token',
            extra={'provider_type': provider_type.value},
        )
        return None

    await OAuthTokenStore(
        user_id=user_id, oauth_provider_id=git_provider.id
    ).store_tokens(
        access_token=str(data['access_token']),
        refresh_token=str(data['refresh_token']),
        access_token_expires_at=_epoch_to_datetime(data.get('access_token_expires_at')),
        refresh_token_expires_at=_epoch_to_datetime(
            data.get('refresh_token_expires_at')
        ),
    )
    return git_provider


# ── routes ────────────────────────────────────────────────────────────────


def _login_redirect_url(
    request: Request, provider_id: int, redirect_url: str, mode: str
) -> str:
    """Build the canonical ``/oauth/{provider_id}/login`` URL, forwarding the
    ``redirect_url`` and ``mode`` query params so the underlying login flow
    receives them."""
    web_url = get_web_url(request)
    target = f'{web_url}/oauth/{provider_id}/login'
    params: dict[str, str] = {}
    if redirect_url:
        params['redirect_url'] = redirect_url
    if mode and mode != 'login':
        params['mode'] = mode
    if params:
        target = f'{target}?{urlencode(params)}'
    return target


@oauth_v2_router.get('/idp-login')
async def oauth_v2_idp_login(
    request: Request,
    redirect_url: str = '',
    mode: str = 'login',
):
    """Redirect to ``/oauth/<id>/login`` of the first available IDP provider.

    Convenience entry point so callers do not need to know the concrete OAuth
    provider ID. Returns ``404`` when no IDP provider is configured.
    """
    provider = await AuthProviderStore().get_first_idp()
    if provider is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='No IDP OAuth provider is configured',
        )
    return RedirectResponse(
        _login_redirect_url(request, provider.id, redirect_url, mode),
        status_code=302,
    )


@oauth_v2_router.get('/{provider_id}/login')
async def oauth_v2_login(
    request: Request,
    provider_id: int,
    redirect_url: str = '',
    mode: Literal['login', 'link'] = 'login',
):
    """Start an OAuth flow at the configured provider.

    Encodes an encrypted state blob (redirect URL, mode, nonce) and redirects
    the browser to the provider's authorization URL.
    """
    provider = await _get_provider(provider_id)
    _require_enabled_provider(provider)

    # Integrated IDP is handled by its own routes (registered before this
    # router): intercept by kind and redirect to its dedicated email+password
    # login page instead of building an external OAuth URL.
    if provider.kind == PasswordProviderDetails.__name__:
        from server.routes.idp import IDP_LOGIN_PATH

        web_url = get_web_url(request)
        target = f'{web_url}/oauth/{IDP_LOGIN_PATH}'
        params: dict[str, str] = {}
        if redirect_url:
            params['redirect_url'] = redirect_url
        if mode and mode != 'login':
            params['mode'] = mode
        if params:
            target = f'{target}?{urlencode(params)}'
        return RedirectResponse(target, status_code=302)

    # SAML IDPs speak a different protocol end-to-end (signed AuthnRequest,
    # POST-bound ACS) -- handed off to their own router (``server.routes.saml``)
    # rather than building an OAuth2 authorization URL below.
    if provider.kind == SamlProviderDetails.__name__:
        web_url = get_web_url(request)
        target = f'{web_url}/saml/{provider_id}/login'
        params = {}
        if redirect_url:
            params['redirect_url'] = redirect_url
        if params:
            target = f'{target}?{urlencode(params)}'
        return RedirectResponse(target, status_code=302)

    _require_oauth_provider(provider)
    state = OAuthState(
        redirect_url=redirect_url,
        mode=mode,
        nonce=str(time.time()),
    )
    return RedirectResponse(_authorization_url(request, provider, state))


def _authorization_url(
    request: Request,
    provider: AuthProvider,
    state: OAuthState,
    extra_params: dict[str, str] | None = None,
) -> str:
    """The provider's authorization URL for ``state``, returning to our callback."""
    details = _oauth_details(provider)
    auth_url = details.authorization_url
    if not auth_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'Provider {provider.id} has no authorization_url',
        )

    web_url = get_web_url(request)
    params = {
        'client_id': details.client_id,
        'redirect_uri': f'{web_url}/oauth/{provider.id}/callback',
        'response_type': 'code',
        'state': _encrypt_state(state.model_dump()),
    }
    scopes = details.scopes or []
    if scopes:
        params['scope'] = ' '.join(scopes)
    if extra_params:
        params.update(extra_params)

    separator = '&' if '?' in auth_url else '?'
    return f'{auth_url}{separator}{urlencode(params)}'


_GITHUB_APP_SETUP_ACTIONS = frozenset({'install', 'update', 'request'})


@oauth_v2_router.get('/{provider_id}/callback')
async def oauth_v2_callback(
    request: Request,
    provider_id: int,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    installation_id: str | None = None,
    setup_action: str | None = None,
):
    """Provider redirect target for the new OAuth path.

    Exchanges the code, persists tokens, and either links the provider to the
    signed-in user (``link`` mode) or completes a login (``login`` mode).
    """
    provider = await _get_provider(provider_id)
    _require_enabled_provider(provider)

    # Password and SAML callbacks are handled by dedicated routes; checked
    # first, unconditionally, so this 404s on provider kind alone regardless
    # of whatever ``code``/``state`` a caller happens to send.
    _require_oauth_provider(provider)

    if error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f'OAuth provider returned error: {error}',
        )
    # A GitHub App installation started on GitHub redirects here with no state
    # (it did not begin at our /login), so there is nothing to exchange or link.
    if not state and setup_action in _GITHUB_APP_SETUP_ACTIONS:
        return RedirectResponse(
            f'{get_web_url(request)}/settings/integrations', status_code=302
        )
    if not code or not state:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Missing code or state in OAuth callback',
        )

    try:
        state_data = OAuthState(**_decrypt_state(state))
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Invalid or tampered OAuth state',
        ) from exc

    if state_data.mode == 'link':
        link_user_id = _verify_link_state(request, state_data)

    web_url = get_web_url(request)
    redirect_uri = f'{web_url}/oauth/{provider_id}/callback'

    token_data = await _exchange_code(provider, code, redirect_uri)
    access_token, refresh_token, access_exp, refresh_exp = _parse_token_response(
        token_data
    )

    is_legacy_keycloak = (
        _oauth_details(provider).legacy_keycloak_git_provider_id is not None
    )
    if state_data.mode == 'link':
        user_id = link_user_id
        # Best-effort userinfo for the external subject link. A Keycloak
        # identity is checked against the user below, so it has no fallback.
        try:
            userinfo = await _get_userinfo(provider, token_data, access_token)
            subject = str(userinfo['sub'] or user_id)
        except HTTPException:
            if is_legacy_keycloak:
                raise
            subject = user_id
        if is_legacy_keycloak:
            await _require_keycloak_identity_matches_user(
                provider.id, uuid.UUID(user_id), subject
            )
        await AuthProviderUserStore().link(
            oauth_provider_id=provider.id,
            user_id=uuid.UUID(user_id),
            external_subject_id=subject,
        )
        await invalidate_user_id_cache(_oauth_details(provider).provider_type, subject)
    else:
        claims = await _get_claims(provider, token_data, access_token)
        userinfo = map_oauth_claims(claims, _oauth_details(provider).attribute_mapping)
        try:
            user_id = await _resolve_or_create_user(provider, userinfo)
        except UserLimitReachedError:
            logger.warning(
                'oauth_v2:user_limit_reached', extra={'provider_id': provider.id}
            )
            await record_sign_in_refused(
                request, provider.title, 'user_limit_reached', email=userinfo['email']
            )
            return RedirectResponse(
                f'{web_url}/login?user_limit_reached=true', status_code=302
            )
        except HTTPException as exc:
            await record_sign_in_refused(
                request, provider.title, str(exc.detail), email=userinfo['email']
            )
            raise
        if await UserStore.is_user_disabled(user_id):
            await record_sign_in_refused(
                request, provider.title, 'account_disabled', user_id=user_id
            )
            return RedirectResponse(
                f'{web_url}/login?account_disabled=true', status_code=302
            )
        joined_org_ids = await _add_user_to_mapped_orgs(
            _oauth_details(provider).group_org_mappings,
            user_id,
            _asserted_groups(claims),
        )
        member = await UserStore.get_user_by_id(user_id) if joined_org_ids else None
        if member:
            for org_id in joined_org_ids:
                await record_member_joined(request, member, org_id, ROLE_MEMBER)

    token_store = OAuthTokenStore(
        user_id=uuid.UUID(user_id),
        oauth_provider_id=provider.id,
    )
    await token_store.store_tokens(
        access_token=access_token,
        refresh_token=refresh_token,
        access_token_expires_at=access_exp,
        refresh_token_expires_at=refresh_exp,
    )

    # ``provider`` is a login IDP whose own token exchange only ever yields
    # a Keycloak token (see ``OAuthProviderDetails.legacy_keycloak_git_provider_id``) --
    # additionally fetch and store the real git-provider token so repo
    # access works the same way it did for the pre-OAuth-v2 Keycloak login
    # path (``TokenManager.store_idp_tokens``), not just the login session.
    details = provider.details
    keycloak_git_provider: AuthProvider | None = None
    if (
        isinstance(details, OAuthProviderDetails)
        and details.legacy_keycloak_git_provider_id is not None
    ):
        keycloak_git_provider = await _store_legacy_keycloak_git_token(
            git_provider_id=details.legacy_keycloak_git_provider_id,
            user_id=uuid.UUID(user_id),
            keycloak_access_token=access_token,
        )
        if keycloak_git_provider is None and state_data.mode == 'link':
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail='Could not fetch the git provider token from Keycloak',
            )

    # Password sessions never refresh a login token, so the middleware never
    # starts this sync for them. Must run after the GitLab token is stored:
    # the sync reads it from ``oauth_tokens``.
    if (
        is_oauth_v2_login_enabled()
        and isinstance(details, OAuthProviderDetails)
        and (
            details.provider_type == ProviderType.GITLAB
            or (
                keycloak_git_provider is not None
                and _oauth_details(keycloak_git_provider).provider_type
                == ProviderType.GITLAB
            )
        )
    ):
        schedule_gitlab_repo_sync(user_id)

    redirect_url = state_data.redirect_url or '/'

    if state_data.mode == 'login':
        # A sign-in counts even when the terms of service are not yet accepted.
        await UserStore.record_login(user_id)

        # Mirror the legacy Keycloak callback: derive ``accepted_tos`` from
        # the user row so the cookie reflects the real TOS state, and
        # redirect to the TOS page when it has not been accepted yet.
        user = await UserStore.get_user_by_id(user_id)
        await UserStore.grant_super_admin_if_listed(user)
        has_accepted_tos = user is not None and has_accepted_current_tos(
            user.accepted_tos
        )
        if not has_accepted_tos:
            encoded_redirect_url = quote(redirect_url, safe='')
            redirect_url = f'{web_url}/accept-tos?redirect_url={encoded_redirect_url}'
        response = RedirectResponse(redirect_url, status_code=302)
        _set_oauth_v2_cookie(
            request=request,
            response=response,
            user_id=user_id,
            access_token_expires_at=access_exp,
            accepted_tos=has_accepted_tos,
            idp_provider_id=provider.id,
            refresh_token_expires_at=refresh_exp,
        )
        if user:
            await record_auth_event(
                request,
                AUTH_LOGIN_SUCCEEDED,
                user,
                signing_in=True,
                provider=provider.title,
            )
    else:
        response = RedirectResponse(redirect_url, status_code=302)
        response.delete_cookie(
            LINK_NONCE_COOKIE,
            path='/oauth',
            secure=web_url.startswith('https'),
            httponly=True,
            samesite='lax',
        )
    return response


def _verify_link_state(request: Request, state: OAuthState) -> str:
    """Return the user to link, if this browser started the link flow.

    The state alone names the user, so without this an attacker could send
    their own ``start_url`` to a victim and capture the victim's provider
    identity and tokens. The session cookie can't be checked instead: it is
    ``SameSite=strict`` in production, so the provider's redirect lacks it.
    """
    if not state.user_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Link flow missing user_id in state',
        )
    cookie_nonce = request.cookies.get(LINK_NONCE_COOKIE)
    if not (
        state.nonce
        and cookie_nonce
        and secrets.compare_digest(cookie_nonce, state.nonce)
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Link flow was not started by this browser',
        )
    if time.time() - state.issued_at > LINK_STATE_TTL_SECONDS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Link flow expired; start it again',
        )
    return state.user_id


async def _require_keycloak_identity_matches_user(
    provider_id: int, user_id: uuid.UUID, subject: str
) -> None:
    """Refuse a link that would attach someone else's Keycloak identity.

    ``AuthProviderUserStore.link`` re-points an existing subject to whichever
    user is linking, so without this a user who signed in as a different
    GitHub account would take over that account's login.
    """
    link_store = AuthProviderUserStore()
    owner = await link_store.get(provider_id, subject)
    own_link = await link_store.get_by_user(user_id, provider_id)
    if (owner is not None and owner.user_id != user_id) or (
        own_link is not None and own_link.external_subject_id != subject
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='This account does not match the one linked to your user',
        )


@oauth_v2_router.post(
    '/{provider_id}/link', dependencies=[Depends(reject_service_account)]
)
async def oauth_v2_link(
    request: Request,
    provider_id: int,
    user_id: str = Depends(get_user_id),
):
    """Link a git provider to the signed-in user.

    Returns a JSON body with a ``start_url``: the provider's authorization
    URL, carrying an encrypted link-mode state bound to ``user_id``. It also
    sets a nonce cookie that the callback matches against the state. The
    frontend navigates the browser to it; the callback completes the link.
    """
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Authentication required to link a provider',
        )
    provider = await _get_provider(provider_id)
    if provider.is_idp and not (
        isinstance(provider.details, OAuthProviderDetails)
        and provider.details.provider_type in GIT_PROVIDER_TYPES
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Cannot link an IDP provider; use login instead',
        )
    _require_enabled_provider(provider)
    _require_oauth_provider(provider)
    # In legacy mode the git app only has Keycloak's callback URLs registered,
    # so its own authorization URL is rejected; go through the Keycloak
    # federated login row instead. No row, or a disabled one, means the git
    # provider is configured directly.
    authorizing_provider = provider
    extra_params = None
    if isinstance(provider.details, OAuthProviderDetails):
        legacy_idp = await AuthProviderStore().get_enabled_legacy_keycloak_idp(
            provider.id
        )
        if legacy_idp is not None:
            authorizing_provider = legacy_idp
            # Without it a live Keycloak session skips GitHub and hands back
            # the token that was just rejected.
            extra_params = {'prompt': 'login'}
    web_url = get_web_url(request)
    link_state = OAuthState(
        redirect_url=f'{web_url}/settings/integrations',
        mode='link',
        user_id=user_id,
        nonce=secrets.token_urlsafe(32),
        issued_at=time.time(),
    )
    response = JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            'start_url': _authorization_url(
                request, authorizing_provider, link_state, extra_params
            )
        },
    )
    # ``lax``, unlike the session cookie, so the provider's top-level
    # redirect back to the callback carries it.
    response.set_cookie(
        key=LINK_NONCE_COOKIE,
        value=link_state.nonce,
        max_age=LINK_NONCE_COOKIE_MAX_AGE,
        path='/oauth',
        secure=web_url.startswith('https'),
        httponly=True,
        samesite='lax',
    )
    return response


@oauth_v2_router.delete(
    '/{provider_id}',
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(reject_service_account)],
)
async def oauth_v2_unlink(
    provider_id: int,
    user_id: str = Depends(get_user_id),
):
    """Unlink a provider from the signed-in user.

    Removes the ``auth_provider_users`` link and the stored ``oauth_tokens``
    row. The v2 replacement for ``kc_action=idp_link`` / ``unlink_idp``.
    """
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Authentication required to unlink a provider',
        )
    provider = await _get_provider(provider_id)
    if provider.is_idp:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Cannot unlink an IDP provider',
        )

    user_uuid = uuid.UUID(user_id)
    link_store = AuthProviderUserStore()
    link = await link_store.get_by_user(user_uuid, provider.id)
    if link is not None:
        await link_store.unlink(provider.id, link.external_subject_id)
        if isinstance(provider.details, OAuthProviderDetails):
            await invalidate_user_id_cache(
                provider.details.provider_type, link.external_subject_id
            )
    token_store = OAuthTokenStore(user_id=user_uuid, oauth_provider_id=provider.id)
    await token_store.delete_tokens()
    return None


@oauth_v2_router.get('/providers')
async def oauth_v2_list_providers():
    """List configured OAuth providers (Phase 1 introspection/debug).

    Includes disabled rows -- this endpoint exists to show an operator what is
    configured, which is exactly what ``enabled`` is part of.
    """
    store = AuthProviderStore()
    providers = await store.list_all()
    return {
        'providers': [
            {
                'id': p.id,
                'kind': p.kind,
                'title': p.title,
                'is_idp': p.is_idp,
                'enabled': p.enabled,
            }
            for p in providers
        ]
    }


class GitProviderStatus(BaseModel):
    """A git provider defined in ``auth_providers``, with whether the signed-in
    user has linked it (i.e. has an ``oauth_tokens`` row for it).
    """

    id: int
    title: str
    icon: str | None
    color: str
    provider_type: str
    connected: bool
    # The provider rejected the linked token; only re-linking fixes it.
    needs_reconnect: bool


def _needs_reconnect(token: OAuthToken | None) -> bool:
    return token is not None and token.invalidated_at is not None


@oauth_v2_router.get('/git-providers', response_model=list[GitProviderStatus])
async def oauth_v2_list_git_providers(
    user_id: str = Depends(get_user_id),
) -> list[GitProviderStatus]:
    """Git providers the signed-in user can connect, with link status.

    Backs the Integrations settings page when ``ENABLE_OAUTH_V2_LOGIN`` is on:
    the cards come from the ``auth_providers`` git rows and the connected state
    from ``oauth_tokens``. No secrets or provider URLs are returned.
    """
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Authentication required',
        )
    user_uuid = uuid.UUID(user_id)
    result: list[GitProviderStatus] = []
    # Disabled rows are hidden from this list, *unless* the user already has
    # a token for one: that connection still works (see
    # ``SaasUserAuth._v2_get_provider_tokens``), so dropping the card would
    # leave the user with no way to disconnect it.
    for provider in await AuthProviderStore().get_git_providers(enabled_only=False):
        if not isinstance(provider.details, OAuthProviderDetails):
            continue
        token = await OAuthTokenStore(
            user_id=user_uuid, oauth_provider_id=provider.id
        ).get_raw()
        if token is None and not provider.enabled:
            continue
        result.append(
            GitProviderStatus(
                id=provider.id,
                title=provider.title,
                icon=provider.icon,
                color=provider.color,
                provider_type=provider.details.provider_type.value,
                connected=token is not None,
                needs_reconnect=_needs_reconnect(token),
            )
        )
    return result


class GitProviderCheckResult(BaseModel):
    id: int
    status: GitTokenCheckStatus
    needs_reconnect: bool


@oauth_v2_router.post(
    '/git-providers/{provider_id}/check',
    response_model=GitProviderCheckResult,
    dependencies=[Depends(reject_service_account)],
)
async def oauth_v2_check_git_provider(
    provider_id: int,
    user_id: str = Depends(get_user_id),
    user_secrets: Secrets | None = Depends(get_secrets),
) -> GitProviderCheckResult:
    """Test the signed-in user's linked token against the provider's API.

    One provider call per request; a rejection sets ``needs_reconnect`` until
    the user re-links. Backs the Integrations page check and its "Test
    connection" button.
    """
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail='Authentication required',
        )
    provider = await _get_provider(provider_id)
    details = provider.details
    if (
        not isinstance(details, OAuthProviderDetails)
        or details.provider_type not in GIT_PROVIDER_TYPES
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f'Git provider {provider_id} not found',
        )
    provider_type = details.provider_type
    host = None
    if user_secrets and provider_type in user_secrets.provider_tokens:
        host = user_secrets.provider_tokens[provider_type].host
    if provider_type in (ProviderType.GITLAB, ProviderType.GITHUB):
        # The token belongs to this provider's instance. The user's stored host
        # is keyed by provider type, so it may be another GitLab's or GitHub's.
        host = get_provider_host(provider) or host

    user_uuid = uuid.UUID(user_id)
    check_status = await check_git_provider_token(
        user_uuid, provider, provider_type, _idp_token_host(provider_type, host)
    )
    if check_status is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='Git provider not connected',
        )
    token = await OAuthTokenStore(
        user_id=user_uuid, oauth_provider_id=provider.id
    ).get_raw()
    return GitProviderCheckResult(
        id=provider.id,
        status=check_status,
        needs_reconnect=_needs_reconnect(token),
    )


class PublicIdpProvider(BaseModel):
    """A single login IDP, as shown on the unauthenticated "Let's Get
    Started" screen -- see ``oauth_v2_list_idp_providers``. Never carries
    anything from ``details`` beyond the OAuth brand (``provider_type``),
    which is not sensitive and only used to pick a fallback icon client-side
    when ``icon`` is unset.
    """

    id: int
    title: str
    icon: str | None
    color: str
    provider_type: str | None


@oauth_v2_router.get('/idp-providers', response_model=list[PublicIdpProvider])
async def oauth_v2_list_idp_providers() -> list[PublicIdpProvider]:
    """Public, unauthenticated list of configured login IDPs.

    Backs the "Let's Get Started" login screen when
    ``ENABLE_OAUTH_V2_LOGIN`` is on: unlike ``GET /oauth/idp-login`` (which
    silently picks one IDP and redirects), this lets the frontend render a
    button per configured IDP -- using each row's own branding -- so an
    admin who has configured more than one login IDP doesn't lose the
    "choose how to sign in" screen the legacy (Keycloak-era) ``/login`` page
    always had.

    Deliberately distinct from ``GET /api/admin/oauth-providers`` (admin,
    permission-gated, full ``details`` with masked secrets) and from ``GET
    /oauth/providers`` above (unauthenticated, but a debug/introspection
    endpoint not meant for product UI and not filtered to IDPs): this one is
    the only "safe to point untrusted/unauthenticated UI at" shape -- no
    secrets, no non-IDP (git provider) rows, no ``client_id``/URLs.
    """
    providers = await AuthProviderStore().get_idp_providers()
    return [
        PublicIdpProvider(
            id=p.id,
            title=p.title,
            icon=p.icon,
            color=p.color,
            provider_type=(
                p.details.provider_type.value
                if isinstance(p.details, OAuthProviderDetails)
                else None
            ),
        )
        for p in providers
    ]
