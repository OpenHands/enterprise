"""Token refresh callbacks for the OAuth v2 path (Phase 2).

The ``OAuthTokenStore.get_valid_access_token`` refresh callback contract
returns a dict with ``access_token``, ``refresh_token``, and tz-aware
``access_token_expires_at`` / ``refresh_token_expires_at`` datetimes (``None``
for never-expires). These helpers build callbacks that hit the provider's
``token_url`` with ``grant_type=refresh_token`` and normalize the response
into that shape, independent of the legacy ``TokenManager`` / ``auth_tokens``
table.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx

from openhands.app_server.integrations.service_types import ProviderType
from openhands.app_server.services.jwt_service import JwtAudience
from openhands.app_server.utils.http_session import httpx_verify_option
from openhands.app_server.utils.logger import openhands_logger as logger
from server.auth.provider_refresh import (
    RefreshTokenRejectedError as RefreshTokenRejectedError,
)
from server.auth.provider_refresh import (
    post_git_token_refresh,
    refresh_error_code,
)
from storage.auth_provider import AuthProvider
from storage.auth_provider_details import (
    DEFAULT_PERMITTED_DRIFT_SECONDS,
    GIT_PROVIDER_TYPES,
    OAuthProviderDetails,
)
from storage.auth_provider_store import AuthProviderStore
from storage.oauth_token_store import OAuthTokenStore, RefreshResult

# HTTP timeout for external token-endpoint refresh calls.
REFRESH_HTTP_TIMEOUT = 15.0

# Token-endpoint ``error`` codes meaning the refresh token itself is dead.
# ``invalid_grant`` is RFC 6749 section 5.2; GitHub sends ``bad_refresh_token``
# with a 200 status.
REJECTED_REFRESH_ERRORS = frozenset({'invalid_grant', 'bad_refresh_token'})


def _oauth_details(provider: AuthProvider) -> OAuthProviderDetails:
    assert isinstance(provider.details, OAuthProviderDetails)
    return provider.details


def get_token_url(provider: AuthProvider) -> str | None:
    """``token_url`` for a provider, or ``None`` for a non-OAuth2 kind.

    Non-OAuth2 providers (currently just the integrated/password IDP) have
    no external token endpoint to refresh against -- callers use this (rather
    than ``_oauth_details``, which asserts the kind) exactly where that is a
    normal, expected case, not a bug.
    """
    details = provider.details
    return details.token_url if isinstance(details, OAuthProviderDetails) else None


def get_gitlab_base_url(provider: AuthProvider) -> str | None:
    """Base URL (``https://host[/prefix]``) of the GitLab instance behind ``provider``.

    Taken from the provider's OAuth endpoints, which GitLab serves under
    ``/oauth/``. ``None`` when the provider has no usable endpoint URL.
    """
    details = provider.details
    if not isinstance(details, OAuthProviderDetails):
        return None
    for url in (details.token_url, details.authorization_url):
        if url and '/oauth/' in url:
            base = url.split('/oauth/', 1)[0].rstrip('/')
            if base.startswith(('http://', 'https://')):
                return base
    return None


def get_gitlab_host(provider: AuthProvider) -> str | None:
    """``get_gitlab_base_url`` without the scheme, the format of ``GITLAB_HOST``."""
    base_url = get_gitlab_base_url(provider)
    return base_url.split('://', 1)[1] if base_url else None


def get_github_host(provider: AuthProvider) -> str | None:
    """Host of the GitHub instance behind ``provider``.

    ``github.com`` for the hosted service, the server's own host for GitHub
    Enterprise Server. Taken from the provider's OAuth endpoints, which GitHub
    serves under ``/login/oauth/``. ``None`` when the provider has no usable
    endpoint URL.
    """
    details = provider.details
    if not isinstance(details, OAuthProviderDetails):
        return None
    for url in (details.token_url, details.authorization_url):
        if url and '/login/oauth/' in url:
            host = urlsplit(url).netloc
            if host:
                return host
    return None


def get_provider_host(provider: AuthProvider) -> str | None:
    """The host of the self-hostable git instance behind ``provider``, if any.

    Only GitLab and GitHub can run on a host other than their hosted service.
    """
    details = provider.details
    if not isinstance(details, OAuthProviderDetails):
        return None
    if details.provider_type == ProviderType.GITLAB:
        return get_gitlab_host(provider)
    if details.provider_type == ProviderType.GITHUB:
        return get_github_host(provider)
    return None


def get_permitted_drift_seconds(provider: AuthProvider) -> int:
    """Clock-drift margin for a provider, defaulted for non-OAuth2 kinds."""
    details = provider.details
    if isinstance(details, OAuthProviderDetails):
        return details.permitted_drift_seconds
    return DEFAULT_PERMITTED_DRIFT_SECONDS


def _parse_token_body(response: httpx.Response) -> dict:
    """Token-endpoint body as a dict, JSON or form-encoded."""
    if 'application/json' in response.headers.get('content-type', ''):
        return response.json()
    parsed = parse_qs(response.text)
    return {
        k: (
            int(v[0])
            if k in {'expires_in', 'refresh_token_expires_in', 'refresh_expires_in'}
            else v[0]
        )
        for k, v in parsed.items()
    }


def _parse_token_response(
    token_data: dict,
) -> tuple[str, str | None, datetime | None, datetime | None]:
    """Normalize a provider refresh response.

    Returns ``(access_token, refresh_token, access_expires_at, refresh_expires_at)``.
    ``None`` expiry means "never expires" — mirroring the ``oauth_tokens`` schema.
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


async def refresh_oauth_token(
    provider: AuthProvider, refresh_token: str, *, git_refresh: bool = False
) -> dict[str, object]:
    """Exchange a refresh token for a new token pair at the provider's ``token_url``.

    Returns the normalized ``RefreshResult`` dict (datetimes, ``None`` for
    never-expires) expected by ``OAuthTokenStore.get_valid_access_token``.
    """
    details = _oauth_details(provider)
    token_url = details.token_url
    if not token_url:
        raise ValueError(f'Provider {provider.id} has no token_url')

    payload: dict[str, str] = {
        'grant_type': 'refresh_token',
        'refresh_token': refresh_token,
        'client_id': details.client_id,
    }
    client_secret = (
        details.client_secret.get_secret_value() if details.client_secret else None
    )
    if client_secret:
        payload['client_secret'] = client_secret

    async with httpx.AsyncClient(
        verify=httpx_verify_option(), timeout=REFRESH_HTTP_TIMEOUT
    ) as client:
        headers = {'Accept': 'application/json'}
        if git_refresh:
            response = await post_git_token_refresh(
                client, token_url, data=payload, headers=headers
            )
        else:
            response = await client.post(token_url, data=payload, headers=headers)
        error_code = refresh_error_code(response)
        if error_code in REJECTED_REFRESH_ERRORS:
            logger.warning(
                'oauth_v2 refresh token rejected provider=%s status=%s error=%s',
                provider.id,
                response.status_code,
                error_code,
            )
            raise RefreshTokenRejectedError(
                f'Provider {provider.id} rejected the refresh token: {error_code}'
            )
        if response.status_code >= 400:
            logger.warning(
                'oauth_v2 refresh failed provider=%s status=%s body=%s',
                provider.id,
                response.status_code,
                response.text,
            )
            raise ValueError(
                f'Token refresh failed at provider {provider.id}: '
                f'status {response.status_code}'
            )
        token_data = _parse_token_body(response)

    access_token, new_refresh, access_exp, refresh_exp = _parse_token_response(
        token_data
    )
    return {
        'access_token': access_token,
        'refresh_token': new_refresh if new_refresh else refresh_token,
        'access_token_expires_at': access_exp,
        'refresh_token_expires_at': refresh_exp,
    }


def make_refresh_callback(
    provider: AuthProvider,
) -> Callable[[str, datetime | None, datetime | None], Awaitable[RefreshResult | None]]:
    """Build a ``RefreshCallback`` bound to ``provider``.

    The callback ignores the expiry arguments (``OAuthTokenStore`` already
    decided a refresh is needed) and delegates to :func:`refresh_oauth_token`.
    """

    async def _callback(
        refresh_token: str,
        _access_expires_at: datetime | None,
        _refresh_expires_at: datetime | None,
    ) -> RefreshResult | None:
        return await refresh_oauth_token(
            provider,
            refresh_token,
            git_refresh=_oauth_details(provider).provider_type in GIT_PROVIDER_TYPES,
        )

    return _callback


async def get_oauth_v2_git_token(
    user_id: str,
    provider_type: ProviderType,
    auth_provider_id: int | None = None,
) -> str | None:
    """Read the git token from ``oauth_tokens``, refreshing if due; never calls Keycloak.

    ``auth_provider_id`` names the exact provider row. Without it the user's
    newest linked provider of ``provider_type`` is used, which is only right
    when the user has linked one.
    """
    user_uuid = UUID(user_id)
    if auth_provider_id is None:
        provider = await AuthProviderStore().get_linked_git_provider(
            user_uuid, provider_type.value
        )
    else:
        provider = await AuthProviderStore().get_by_id(auth_provider_id)
        if provider is None or _oauth_details(provider).provider_type != provider_type:
            raise ValueError(
                f'Provider {auth_provider_id} is not a {provider_type.value} provider'
            )
    if provider is None:
        return None
    return await OAuthTokenStore(
        user_id=user_uuid, oauth_provider_id=provider.id
    ).get_valid_access_token(
        permitted_drift_seconds=get_permitted_drift_seconds(provider),
        refresh=make_refresh_callback(provider),
    )


def create_oauth_v2_cookie_payload(
    user_id: str,
    access_token_expires_at: datetime | None,
    accepted_tos: bool,
    idp_provider_id: int | None,
) -> dict:
    """Build the signed JWT payload for the ``openhands_auth`` cookie.

    ``idp_provider_id`` identifies the ``auth_providers`` row this session
    authenticated against -- every IDP a session can authenticate against,
    including the integrated/password one (a real row since migration 179),
    has a real id here. Carrying it in the cookie lets IDP-token refresh look
    the provider up directly instead of probing every currently-configured
    IDP and guessing from unrelated global state -- see
    ``SaasUserAuth._v2_get_idp_access_token``. The key is always present
    (even when the caller passes ``None``) so decoders can tell a cookie
    minted before this field existed (key absent entirely) apart from one
    that explicitly carries no provider id.
    """
    import time

    return {
        'user_id': user_id,
        'access_token_expires_at': (
            int(access_token_expires_at.timestamp())
            if access_token_expires_at
            else None
        ),
        'accepted_tos': accepted_tos,
        'idp_provider_id': idp_provider_id,
        'iat': int(time.time()),
    }


# Cookie Max-Age cap: 30 days, per the Phase 2 spec.
COOKIE_MAX_AGE_CAP_SECONDS = 30 * 24 * 3600


def compute_cookie_max_age(
    refresh_token_expires_at: datetime | None,
) -> int:
    """Cookie ``Max-Age`` = IDP refresh-token expiry, capped at 30 days.

    ``None`` (never-expires) or a non-positive delta falls back to the cap.
    """
    if refresh_token_expires_at is None:
        return COOKIE_MAX_AGE_CAP_SECONDS
    exp = refresh_token_expires_at
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    delta = int((exp - datetime.now(timezone.utc)).total_seconds())
    if delta <= 0:
        return COOKIE_MAX_AGE_CAP_SECONDS
    return min(delta, COOKIE_MAX_AGE_CAP_SECONDS)


def sign_oauth_v2_cookie(payload: dict, max_age_seconds: int) -> str:
    """Sign the cookie payload as a JWS with the given lifetime."""
    from storage.encrypt_utils import get_jwt_service

    return get_jwt_service().create_jws_token(
        payload,
        expires_in=timedelta(seconds=max_age_seconds),
        audience=JwtAudience.SESSION,
    )
