"""Tests for the OAuth v2 cookie auth path in ``SaasUserAuth`` (Phase 2, OHE-3295).

Covers:
- ``saas_user_auth_from_oauth_v2_cookie`` — cookie decode, user lookup,
  accepted_tos propagation, blacklist enforcement.
- ``get_access_token`` v2 path — IDP token resolution via ``OAuthTokenStore``,
  refresh trigger, ``refreshed`` flag, expiry update.
- ``get_provider_tokens`` v2 path — git-provider token resolution from
  ``oauth_tokens`` with refresh callback, ``ProviderToken`` mapping.
- Dual-cookie fallback: ``saas_user_auth_from_cookie`` tries v2 first, then
  legacy.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import jwt
import pytest
from fastapi import HTTPException
from pydantic import SecretStr
from sqlalchemy import select

from openhands.app_server.integrations.service_types import ProviderType
from openhands.app_server.services.jwt_service import JwtAudience, JwtService
from openhands.app_server.user_auth.user_auth import AuthType
from openhands.app_server.utils.encryption_key import EncryptionKey
from server.auth.auth_error import AuthError, TokenRefreshError
from server.auth.saas_user_auth import (
    SaasUserAuth,
    _idp_token_host,
    saas_user_auth_from_cookie,
    saas_user_auth_from_oauth_v2_cookie,
)
from storage.auth_provider_details import OAuthProviderDetails, PasswordProviderDetails
from storage.oauth_token import OAuthToken
from storage.oauth_token_store import OAuthTokenStore
from storage.user_authorization import UserAuthorizationType
from tests.unit.unscoped_jws import mint_unscoped_jws_token


def _make_jwt_service() -> JwtService:
    key = EncryptionKey(kid='test', key=SecretStr('test-secret-key'), active=True)
    return JwtService(keys=[key])


@pytest.fixture
def jwt_svc():
    return _make_jwt_service()


def _active_user() -> MagicMock:
    user = MagicMock()
    user.is_disabled = False
    user.deletion_pending = False
    user.credentials_revoked_at = None
    return user


def _make_v2_cookie(
    jwt_svc: JwtService,
    *,
    user_id: str,
    access_token_expires_at: datetime | None = None,
    accepted_tos: bool = True,
    idp_provider_id: int | None = None,
    omit_idp_provider_id_claim: bool = False,
) -> str:
    """Build a v2 cookie payload.

    ``omit_idp_provider_id_claim`` simulates a cookie minted before the
    ``idp_provider_id`` field existed (the claim key itself absent, not just
    ``None`` valued) — see ``legacy_oauth_v2_cookie`` in ``saas_user_auth.py``.
    """
    import time

    payload = {
        'user_id': user_id,
        'access_token_expires_at': (
            int(access_token_expires_at.timestamp())
            if access_token_expires_at
            else None
        ),
        'accepted_tos': accepted_tos,
        'iat': int(time.time()),
    }
    if not omit_idp_provider_id_claim:
        payload['idp_provider_id'] = idp_provider_id
    return jwt_svc.create_jws_token(
        payload, expires_in=timedelta(days=30), audience=JwtAudience.SESSION
    )


# ── saas_user_auth_from_oauth_v2_cookie ──────────────────────────────────


@pytest.mark.asyncio
async def test_v2_cookie_decode_builds_auth(jwt_svc):
    user_id = str(uuid4())
    cookie = _make_v2_cookie(
        jwt_svc, user_id=user_id, accepted_tos=True, idp_provider_id=7
    )
    mock_user = _active_user()
    mock_user.email = 'a@b.com'
    mock_user.email_verified = True

    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch(
            'server.auth.saas_user_auth.UserStore.get_user_auth_state',
            new=AsyncMock(return_value=mock_user),
        ),
        patch(
            'server.auth.saas_user_auth.UserAuthorizationStore.get_authorization_type',
            new=AsyncMock(return_value=None),
        ),
    ):
        auth = await saas_user_auth_from_oauth_v2_cookie(cookie)

    assert auth.oauth_v2_cookie is True
    assert auth.user_id == user_id
    assert auth.auth_type == AuthType.COOKIE
    assert auth.accepted_tos is True
    assert auth.email == 'a@b.com'
    assert auth.access_token is None  # not carried in cookie
    assert auth.idp_provider_id == 7
    assert auth.legacy_oauth_v2_cookie is False


@pytest.mark.asyncio
async def test_v2_cookie_decode_marks_legacy_cookie_without_idp_provider_id(jwt_svc):
    """A cookie minted before ``idp_provider_id`` existed (the claim key
    itself absent) decodes with ``legacy_oauth_v2_cookie=True`` and
    ``idp_provider_id=None`` so refresh falls back to the pre-id probing
    behavior instead of assuming "no IDP token to refresh"."""
    user_id = str(uuid4())
    cookie = _make_v2_cookie(jwt_svc, user_id=user_id, omit_idp_provider_id_claim=True)
    mock_user = _active_user()
    mock_user.email = 'a@b.com'
    mock_user.email_verified = True

    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch(
            'server.auth.saas_user_auth.UserStore.get_user_auth_state',
            new=AsyncMock(return_value=mock_user),
        ),
        patch(
            'server.auth.saas_user_auth.UserAuthorizationStore.get_authorization_type',
            new=AsyncMock(return_value=None),
        ),
    ):
        auth = await saas_user_auth_from_oauth_v2_cookie(cookie)

    assert auth.idp_provider_id is None
    assert auth.legacy_oauth_v2_cookie is True


@pytest.mark.asyncio
async def test_v2_cookie_missing_user_id_raises(jwt_svc):
    # Build a cookie without user_id by crafting the payload directly.
    payload = {'accepted_tos': True, 'iat': 0}
    cookie = jwt_svc.create_jws_token(
        payload, expires_in=timedelta(days=1), audience=JwtAudience.SESSION
    )
    with patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc):
        with pytest.raises(AuthError, match='missing user_id'):
            await saas_user_auth_from_oauth_v2_cookie(cookie)


@pytest.mark.asyncio
@pytest.mark.parametrize('minted_with_audience', [True, False])
async def test_v2_cookie_rejects_a_jws_minted_for_another_purpose(
    jwt_svc, minted_with_audience
):
    """A token this service signs for something else (here the git-token
    lookup-secret header, ``{user_id, provider_type}``) verifies and names a
    user, but it is not a session cookie and must not log that user in --
    whether it carries its own audience or predates audiences."""
    payload = {'user_id': str(uuid4()), 'provider_type': 'github'}
    if minted_with_audience:
        lookup_token = jwt_svc.create_jws_token(
            payload,
            expires_in=timedelta(days=14),
            audience=JwtAudience.SECRET_LOOKUP,
        )
    else:
        lookup_token = mint_unscoped_jws_token(
            jwt_svc, payload, expires_in=timedelta(days=14)
        )

    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch(
            'server.auth.saas_user_auth.UserStore.get_user_auth_state',
            new=AsyncMock(return_value=_active_user()),
        ) as get_user,
    ):
        with pytest.raises(jwt.InvalidTokenError):
            await saas_user_auth_from_oauth_v2_cookie(lookup_token)

    get_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_v2_cookie_minted_before_audiences_still_logs_in(jwt_svc):
    user_id = str(uuid4())
    cookie = mint_unscoped_jws_token(
        jwt_svc,
        {
            'user_id': user_id,
            'accepted_tos': True,
            'access_token_expires_at': None,
            'idp_provider_id': 7,
        },
        expires_in=timedelta(days=30),
    )

    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch(
            'server.auth.saas_user_auth.UserStore.get_user_auth_state',
            new=AsyncMock(return_value=_active_user()),
        ),
        patch(
            'server.auth.saas_user_auth.UserAuthorizationStore.get_authorization_type',
            new=AsyncMock(return_value=None),
        ),
    ):
        auth = await saas_user_auth_from_oauth_v2_cookie(cookie)

    assert auth.user_id == user_id
    assert auth.accepted_tos is True


@pytest.mark.asyncio
async def test_v2_cookie_blacklisted_email_raises(jwt_svc):
    user_id = str(uuid4())
    cookie = _make_v2_cookie(jwt_svc, user_id=user_id)
    mock_user = _active_user()
    mock_user.email = 'bad@evil.com'
    mock_user.email_verified = True

    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch(
            'server.auth.saas_user_auth.UserStore.get_user_auth_state',
            new=AsyncMock(return_value=mock_user),
        ),
        patch(
            'server.auth.saas_user_auth.UserAuthorizationStore.get_authorization_type',
            new=AsyncMock(return_value=UserAuthorizationType.BLACKLIST),
        ),
    ):
        with pytest.raises(AuthError, match='Access denied'):
            await saas_user_auth_from_oauth_v2_cookie(cookie)


@pytest.mark.asyncio
async def test_v2_cookie_access_token_expires_at_parsed(jwt_svc):
    user_id = str(uuid4())
    ate = datetime.now(timezone.utc) + timedelta(hours=1)
    cookie = _make_v2_cookie(
        jwt_svc, user_id=user_id, access_token_expires_at=ate, accepted_tos=False
    )
    mock_user = _active_user()
    mock_user.email = None
    mock_user.email_verified = False

    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch(
            'server.auth.saas_user_auth.UserStore.get_user_auth_state',
            new=AsyncMock(return_value=mock_user),
        ),
    ):
        auth = await saas_user_auth_from_oauth_v2_cookie(cookie)

    assert auth.access_token_expires_at is not None
    # Within a few seconds of the original (both tz-aware).
    delta = abs((auth.access_token_expires_at - ate).total_seconds())
    assert delta < 2


# ── saas_user_auth_from_cookie dual-cookie fallback ─────────────────────


@pytest.mark.asyncio
async def test_from_cookie_prefers_v2(jwt_svc):
    """When both cookies are present, the v2 cookie wins."""
    user_id = str(uuid4())
    v2_cookie = _make_v2_cookie(jwt_svc, user_id=user_id)
    mock_user = _active_user()
    mock_user.email = 'a@b.com'
    mock_user.email_verified = True

    request = MagicMock()
    request.cookies = {
        'openhands_auth': v2_cookie,
        'keycloak_auth': 'legacy-cookie',
    }

    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch(
            'server.auth.saas_user_auth.UserStore.get_user_auth_state',
            new=AsyncMock(return_value=mock_user),
        ),
        patch(
            'server.auth.saas_user_auth.UserAuthorizationStore.get_authorization_type',
            new=AsyncMock(return_value=None),
        ),
    ):
        auth = await saas_user_auth_from_cookie(request)

    assert auth is not None
    assert auth.oauth_v2_cookie is True
    assert auth.user_id == user_id


@pytest.mark.asyncio
async def test_from_cookie_falls_back_to_legacy(jwt_svc):
    """Without a v2 cookie, the legacy chunked cookie is used."""
    request = MagicMock()
    request.cookies = {'keycloak_auth': 'legacy-chunked'}

    # Patch the legacy signed-token reader so we don't need a real Keycloak JWT.
    legacy_auth = SaasUserAuth(
        user_id='legacy-user',
        refresh_token=SecretStr('rt'),
        auth_type=AuthType.COOKIE,
    )
    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch(
            'server.auth.saas_user_auth.read_chunked_cookie',
            return_value='legacy-chunked',
        ),
        patch(
            'server.auth.saas_user_auth.saas_user_auth_from_signed_token',
            new=AsyncMock(return_value=legacy_auth),
        ),
    ):
        auth = await saas_user_auth_from_cookie(request)

    assert auth is not None
    assert auth.oauth_v2_cookie is False
    assert auth.user_id == 'legacy-user'


@pytest.mark.asyncio
async def test_from_cookie_no_cookie_returns_none(jwt_svc):
    request = MagicMock()
    request.cookies = {}
    with patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc):
        auth = await saas_user_auth_from_cookie(request)
    assert auth is None


# ── get_access_token v2 path ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_v2_get_access_token_refreshes_and_sets_flag(jwt_svc):
    """When the IDP token is expired, get_access_token refreshes and sets refreshed=True.

    The session's provider is resolved directly from ``idp_provider_id``
    (carried in the cookie) rather than by probing every configured IDP.
    """
    user_id = str(uuid4())
    auth = SaasUserAuth(
        user_id=user_id,
        refresh_token=SecretStr(''),
        auth_type=AuthType.COOKIE,
        oauth_v2_cookie=True,
        idp_provider_id=1,
        # Expired → triggers refresh.
        access_token_expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )

    provider = MagicMock()
    provider.id = 1
    provider.details = OAuthProviderDetails(
        provider_type=ProviderType.ENTERPRISE_SSO,
        client_id='cid',
        token_url='https://idp.example.com/token',
        permitted_drift_seconds=60,
    )

    raw_row = MagicMock()
    raw_row.access_token_expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
    raw_row.refresh_token_expires_at = datetime.now(timezone.utc) + timedelta(days=7)

    token_store = MagicMock()
    token_store.get_raw = AsyncMock(return_value=raw_row)

    async def _fake_get_valid(*, permitted_drift_seconds, refresh):
        # Simulate a refresh: invoke the callback so the refreshed flag is set.
        if refresh is not None:
            await refresh('old-rt', None, None)
        return 'fresh-at'

    token_store.get_valid_access_token = AsyncMock(side_effect=_fake_get_valid)

    with (
        patch(
            'storage.auth_provider_store.AuthProviderStore.get_by_id',
            new=AsyncMock(return_value=provider),
        ),
        patch(
            'storage.oauth_token_store.OAuthTokenStore',
            return_value=token_store,
        ),
        patch(
            'server.auth.oauth_v2_refresh.refresh_oauth_token',
            new=AsyncMock(
                return_value={'access_token': 'fresh-at', 'refresh_token': 'rt'}
            ),
        ),
    ):
        token = await auth.get_access_token()

    assert token is not None
    assert token.get_secret_value() == 'fresh-at'
    assert auth.refreshed is True
    assert auth.access_token_expires_at is not None


@pytest.mark.asyncio
async def test_v2_get_access_token_no_refresh_when_valid(jwt_svc):
    """When the IDP token is still valid, no refresh occurs."""
    user_id = str(uuid4())
    auth = SaasUserAuth(
        user_id=user_id,
        refresh_token=SecretStr(''),
        auth_type=AuthType.COOKIE,
        oauth_v2_cookie=True,
        idp_provider_id=1,
        # Still valid (expires in the future).
        access_token_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )

    provider = MagicMock()
    provider.id = 1
    provider.details = OAuthProviderDetails(
        provider_type=ProviderType.ENTERPRISE_SSO,
        client_id='cid',
        token_url='https://idp.example.com/token',
        permitted_drift_seconds=60,
    )

    raw_row = MagicMock()
    raw_row.access_token_expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
    raw_row.refresh_token_expires_at = datetime.now(timezone.utc) + timedelta(days=7)

    token_store = MagicMock()
    token_store.get_raw = AsyncMock(return_value=raw_row)
    token_store.get_valid_access_token = AsyncMock(return_value='valid-at')

    with (
        patch(
            'storage.auth_provider_store.AuthProviderStore.get_by_id',
            new=AsyncMock(return_value=provider),
        ),
        patch(
            'storage.oauth_token_store.OAuthTokenStore',
            return_value=token_store,
        ),
    ):
        token = await auth.get_access_token()

    assert token.get_secret_value() == 'valid-at'
    assert auth.refreshed is False


@pytest.mark.asyncio
async def test_v2_get_access_token_integrated_idp_returns_none_without_probing(
    jwt_svc,
):
    """A session whose ``idp_provider_id`` points at the integrated/password
    IDP (no ``token_url``) has no external token to refresh — resolved
    directly from that one row, not by iterating every configured IDP."""
    user_id = str(uuid4())
    auth = SaasUserAuth(
        user_id=user_id,
        refresh_token=SecretStr(''),
        auth_type=AuthType.COOKIE,
        oauth_v2_cookie=True,
        idp_provider_id=9,
        access_token_expires_at=None,
    )

    integrated_provider = MagicMock()
    integrated_provider.id = 9
    integrated_provider.details = PasswordProviderDetails()

    with patch(
        'storage.auth_provider_store.AuthProviderStore.get_by_id',
        new=AsyncMock(return_value=integrated_provider),
    ) as mock_get_by_id:
        token = await auth.get_access_token()

    assert token is None
    assert auth.refreshed is False
    mock_get_by_id.assert_awaited_once_with(9)


@pytest.mark.asyncio
async def test_v2_get_access_token_no_idp_provider_id_returns_none(jwt_svc):
    """A non-legacy session with no ``idp_provider_id`` at all (should not
    normally happen post-migration-179, but is not a stale-cookie error
    either) resolves to no token without touching the DB."""
    user_id = str(uuid4())
    auth = SaasUserAuth(
        user_id=user_id,
        refresh_token=SecretStr(''),
        auth_type=AuthType.COOKIE,
        oauth_v2_cookie=True,
        idp_provider_id=None,
        legacy_oauth_v2_cookie=False,
        access_token_expires_at=None,
    )

    with patch(
        'storage.auth_provider_store.AuthProviderStore.get_by_id',
    ) as mock_get_by_id:
        token = await auth.get_access_token()

    assert token is None
    mock_get_by_id.assert_not_called()


@pytest.mark.asyncio
async def test_v2_get_access_token_unknown_provider_id_raises_expired(jwt_svc):
    """If the provider the cookie points at no longer exists (deleted /
    reconfigured since the cookie was minted), the cookie is stale."""
    from server.auth.auth_error import ExpiredError

    user_id = str(uuid4())
    auth = SaasUserAuth(
        user_id=user_id,
        refresh_token=SecretStr(''),
        auth_type=AuthType.COOKIE,
        oauth_v2_cookie=True,
        idp_provider_id=404,
        access_token_expires_at=None,
    )

    with patch(
        'storage.auth_provider_store.AuthProviderStore.get_by_id',
        new=AsyncMock(return_value=None),
    ):
        with pytest.raises(ExpiredError):
            await auth._v2_get_idp_access_token()


@pytest.mark.asyncio
async def test_v2_get_access_token_legacy_cookie_falls_back_to_probing(jwt_svc):
    """A legacy cookie (minted before ``idp_provider_id`` existed) still
    resolves via the old probe-every-IDP behavior, and upgrades
    ``idp_provider_id`` on the in-memory auth object once it finds a match
    (so a subsequent cookie re-mint carries the real id going forward)."""
    user_id = str(uuid4())
    auth = SaasUserAuth(
        user_id=user_id,
        refresh_token=SecretStr(''),
        auth_type=AuthType.COOKIE,
        oauth_v2_cookie=True,
        legacy_oauth_v2_cookie=True,
        idp_provider_id=None,
        access_token_expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )

    provider = MagicMock()
    provider.id = 5
    provider.details = OAuthProviderDetails(
        provider_type=ProviderType.ENTERPRISE_SSO,
        client_id='cid',
        permitted_drift_seconds=60,
    )

    raw_row = MagicMock()
    raw_row.access_token_expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
    raw_row.refresh_token_expires_at = datetime.now(timezone.utc) + timedelta(days=7)

    token_store = MagicMock()
    token_store.get_raw = AsyncMock(return_value=raw_row)
    token_store.get_valid_access_token = AsyncMock(return_value='legacy-at')

    with (
        patch(
            'storage.auth_provider_store.AuthProviderStore.get_idp_providers',
            new=AsyncMock(return_value=[provider]),
        ),
        patch(
            'storage.oauth_token_store.OAuthTokenStore',
            return_value=token_store,
        ),
    ):
        token = await auth.get_access_token()

    assert token is not None
    assert token.get_secret_value() == 'legacy-at'
    assert auth.idp_provider_id == 5


# ── get_provider_tokens v2 path ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_v2_get_provider_tokens_builds_mapping(jwt_svc):
    """The v2 path resolves git-provider tokens from oauth_tokens."""
    user_id = str(uuid4())
    auth = SaasUserAuth(
        user_id=user_id,
        refresh_token=SecretStr(''),
        auth_type=AuthType.COOKIE,
        oauth_v2_cookie=True,
    )

    git_provider = MagicMock()
    git_provider.id = 2
    git_provider.details = OAuthProviderDetails(
        provider_type=ProviderType.GITHUB,
        client_id='cid',
        permitted_drift_seconds=60,
    )

    raw_row = MagicMock()
    token_store = MagicMock()
    token_store.get_raw = AsyncMock(return_value=raw_row)
    token_store.get_valid_access_token = AsyncMock(return_value='gh-token')

    # Empty secrets so host resolution uses defaults.
    mock_secrets = MagicMock()
    mock_secrets.provider_tokens = {}

    with (
        patch(
            'storage.auth_provider_store.AuthProviderStore.get_git_providers',
            new=AsyncMock(return_value=[git_provider]),
        ),
        patch(
            'storage.oauth_token_store.OAuthTokenStore',
            return_value=token_store,
        ),
        patch.object(auth, 'get_secrets', new=AsyncMock(return_value=mock_secrets)),
        patch(
            'server.auth.oauth_v2_refresh.make_refresh_callback',
            return_value=AsyncMock(),
        ),
    ):
        result = await auth.get_provider_tokens()

    assert result is not None
    assert ProviderType.GITHUB in result
    assert result[ProviderType.GITHUB].token.get_secret_value() == 'gh-token'


@pytest.mark.asyncio
async def test_v2_gitlab_token_is_addressed_to_the_host_of_its_provider(
    create_git_provider, store_oauth_token, create_user
):
    """A GitLab token read from ``oauth_tokens`` carries its own provider's host,
    not the install-wide ``GITLAB_HOST``."""
    gitlab = await create_git_provider(
        ProviderType.GITLAB, host='https://gitlab.other.example.org'
    )
    user = create_user()
    await store_oauth_token(user.id, gitlab, 'glpat-other')
    auth = SaasUserAuth(
        user_id=str(user.id),
        refresh_token=SecretStr(''),
        auth_type=AuthType.COOKIE,
        oauth_v2_cookie=True,
    )

    with patch.object(auth, 'get_secrets', new=AsyncMock(return_value=None)):
        result = await auth.get_provider_tokens()

    assert result is not None
    assert result[ProviderType.GITLAB].token.get_secret_value() == 'glpat-other'
    assert result[ProviderType.GITLAB].host == 'gitlab.other.example.org'


@pytest.mark.asyncio
async def test_v2_get_provider_tokens_keeps_the_row_on_a_lock_timeout(
    async_session_maker, create_git_provider, store_oauth_token, create_user
):
    """A refresh held by another worker (e.g. a background job) must not cost
    the user their linked token."""
    gitlab = await create_git_provider(ProviderType.GITLAB)
    user = create_user()
    await store_oauth_token(
        user.id,
        gitlab,
        'glpat-expired',
        access_token_expires_at=datetime.now(timezone.utc) - timedelta(minutes=5),
    )
    auth = SaasUserAuth(
        user_id=str(user.id),
        refresh_token=SecretStr(''),
        auth_type=AuthType.COOKIE,
        oauth_v2_cookie=True,
    )
    store = OAuthTokenStore(user_id=user.id, oauth_provider_id=gitlab.id)

    async with async_session_maker() as other_worker, other_worker.begin():
        await other_worker.execute(
            select(OAuthToken)
            .where(OAuthToken.oauth_provider_id == gitlab.id)
            .with_for_update()
        )
        with (
            patch('storage.oauth_token_store.LOCK_TIMEOUT_SECONDS', 1),
            patch.object(
                auth,
                'get_secrets',
                new=AsyncMock(return_value=MagicMock(provider_tokens={})),
            ),
        ):
            # Bounded: deleting the row would wait on the lock held above.
            assert await asyncio.wait_for(auth.get_provider_tokens(), timeout=10) == {}
            with pytest.raises(TokenRefreshError):
                auth.check_provider_token(ProviderType.GITLAB)

    assert await store.get_raw() is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('status_code', 'error', 'rejected'),
    [
        (503, 'temporarily_unavailable', False),
        (400, 'invalid_grant', True),
        (400, 'invalid_client', False),
    ],
)
async def test_v2_git_refresh_failure_keeps_other_provider_usable(
    create_git_provider, store_oauth_token, create_user, status_code, error, rejected
):
    bitbucket = await create_git_provider(ProviderType.BITBUCKET)
    github = await create_git_provider(ProviderType.GITHUB)
    user = create_user()
    await store_oauth_token(user.id, github, 'github-token')
    await store_oauth_token(
        user.id,
        bitbucket,
        'expired-token',
        access_token_expires_at=datetime.now(timezone.utc) - timedelta(minutes=5),
    )
    auth = SaasUserAuth(
        user_id=str(user.id), refresh_token=SecretStr(''), oauth_v2_cookie=True
    )
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.post.return_value = httpx.Response(
        status_code,
        json={'error': error},
        headers={'Retry-After': '60'},
    )
    with (
        patch('server.auth.oauth_v2_refresh.httpx.AsyncClient', return_value=client),
        patch.object(auth, 'get_secrets', return_value=None),
    ):
        tokens = await auth.get_provider_tokens()
    assert tokens is not None and set(tokens) == {ProviderType.GITHUB}
    client.post.assert_awaited_once()
    row = await OAuthTokenStore(
        user_id=user.id, oauth_provider_id=bitbucket.id
    ).get_raw()
    assert row is not None
    assert (row.invalidated_at is not None) == rejected
    if rejected:
        with pytest.raises(HTTPException) as exc:
            auth.check_provider_token(ProviderType.BITBUCKET)
        assert exc.value.status_code == 403
    else:
        with pytest.raises(TokenRefreshError):
            auth.check_provider_token(ProviderType.BITBUCKET)


@pytest.mark.parametrize(
    ('stored_host', 'provider_host', 'expected'),
    [
        (None, 'ghe.example.com', 'ghe.example.com'),
        (None, 'github.com', None),
        (None, None, None),
        ('stored.example.com', 'ghe.example.com', 'stored.example.com'),
    ],
)
def test_idp_token_host_for_github(stored_host, provider_host, expected):
    """A GitHub Enterprise Server token keeps its server's host; ``github.com``
    needs none."""
    assert _idp_token_host(ProviderType.GITHUB, stored_host, provider_host) == expected
