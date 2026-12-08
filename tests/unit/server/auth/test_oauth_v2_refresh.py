"""Tests for the OAuth v2 refresh helpers and cookie utilities (Phase 2, OHE-3295).

Covers:
- ``refresh_oauth_token`` / ``make_refresh_callback`` — token endpoint call +
  normalization (JSON and form-encoded responses, never-expires handling).
- ``compute_cookie_max_age`` — refresh-token expiry → 30-day cap, ``None``
  fallback, non-positive delta fallback.
- ``create_oauth_v2_cookie_payload`` / ``sign_oauth_v2_cookie`` roundtrip.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import SecretStr

from openhands.app_server.integrations.service_types import ProviderType
from openhands.app_server.services.jwt_service import JwtAudience, JwtService
from openhands.app_server.utils.encryption_key import EncryptionKey
from server.auth import oauth_v2_refresh
from storage.auth_provider import AuthProvider
from storage.auth_provider_details import OAuthProviderDetails, PasswordProviderDetails


def _make_jwt_service() -> JwtService:
    key = EncryptionKey(kid='test', key=SecretStr('test-secret-key'), active=True)
    return JwtService(keys=[key])


@pytest.fixture
def jwt_svc():
    return _make_jwt_service()


def _fake_provider(*, token_url='https://example.com/token', client_secret='sec'):
    provider = MagicMock(spec=AuthProvider)
    provider.id = 1
    provider.details = OAuthProviderDetails(
        provider_type=ProviderType.GITHUB,
        client_id='cid',
        client_secret=SecretStr(client_secret) if client_secret else None,
        token_url=token_url,
        permitted_drift_seconds=60,
    )
    return provider


def _patch_httpx(
    token_response: dict, content_type='application/json', status_code=200
):
    response = MagicMock()
    response.status_code = status_code
    response.headers = {'content-type': content_type}
    response.json.return_value = token_response
    if content_type != 'application/json':
        from urllib.parse import urlencode

        response.text = urlencode(token_response)
    client_mock = AsyncMock()
    client_mock.post = AsyncMock(return_value=response)
    client_mock.__aenter__ = AsyncMock(return_value=client_mock)
    client_mock.__aexit__ = AsyncMock(return_value=False)
    return patch(
        'server.auth.oauth_v2_refresh.httpx.AsyncClient', return_value=client_mock
    )


# ── refresh_oauth_token ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_refresh_oauth_token_json_response(jwt_svc):
    provider = _fake_provider()
    token_response = {
        'access_token': 'new-at',
        'refresh_token': 'new-rt',
        'expires_in': 3600,
        'refresh_token_expires_in': 86400,
    }
    with _patch_httpx(token_response):
        result = await oauth_v2_refresh.refresh_oauth_token(provider, 'old-rt')
    assert result['access_token'] == 'new-at'
    assert result['refresh_token'] == 'new-rt'
    assert result['access_token_expires_at'] is not None
    assert result['refresh_token_expires_at'] is not None
    # Datetimes should be tz-aware and in the future.
    now = datetime.now(timezone.utc)
    assert result['access_token_expires_at'] > now
    assert result['refresh_token_expires_at'] > result['access_token_expires_at']


@pytest.mark.asyncio
async def test_refresh_oauth_token_form_encoded_response(jwt_svc):
    provider = _fake_provider()
    token_response = {
        'access_token': 'new-at',
        'refresh_token': 'new-rt',
        'expires_in': '3600',
    }
    with _patch_httpx(token_response, content_type='application/x-www-form-urlencoded'):
        result = await oauth_v2_refresh.refresh_oauth_token(provider, 'old-rt')
    assert result['access_token'] == 'new-at'
    assert result['refresh_token'] == 'new-rt'
    assert result['access_token_expires_at'] is not None


@pytest.mark.asyncio
async def test_refresh_oauth_token_never_expires(jwt_svc):
    """No expires_in → None expiry (never expires)."""
    provider = _fake_provider()
    token_response = {'access_token': 'at', 'refresh_token': 'rt'}
    with _patch_httpx(token_response):
        result = await oauth_v2_refresh.refresh_oauth_token(provider, 'old-rt')
    assert result['access_token_expires_at'] is None
    assert result['refresh_token_expires_at'] is None


@pytest.mark.asyncio
async def test_refresh_oauth_token_no_new_refresh_keeps_old(jwt_svc):
    """If the provider does not return a new refresh_token, keep the old one."""
    provider = _fake_provider()
    token_response = {'access_token': 'at', 'expires_in': 3600}
    with _patch_httpx(token_response):
        result = await oauth_v2_refresh.refresh_oauth_token(provider, 'old-rt')
    assert result['refresh_token'] == 'old-rt'


@pytest.mark.asyncio
async def test_refresh_oauth_token_failure_raises(jwt_svc):
    provider = _fake_provider()
    response = MagicMock()
    response.status_code = 400
    response.text = 'bad request'
    client_mock = AsyncMock()
    client_mock.post = AsyncMock(return_value=response)
    client_mock.__aenter__ = AsyncMock(return_value=client_mock)
    client_mock.__aexit__ = AsyncMock(return_value=False)
    with patch(
        'server.auth.oauth_v2_refresh.httpx.AsyncClient', return_value=client_mock
    ):
        with pytest.raises(ValueError, match='Token refresh failed'):
            await oauth_v2_refresh.refresh_oauth_token(provider, 'old-rt')


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('status_code', 'body', 'content_type'),
    [
        # RFC 6749: a dead refresh token is a 400 ``invalid_grant``.
        (400, {'error': 'invalid_grant'}, 'application/json'),
        (400, {'error': 'invalid_grant'}, 'application/x-www-form-urlencoded'),
        # GitHub reports it with a 200.
        (200, {'error': 'bad_refresh_token'}, 'application/json'),
    ],
)
async def test_refresh_oauth_token_rejected_refresh_token(
    status_code, body, content_type
):
    with _patch_httpx(body, content_type=content_type, status_code=status_code):
        with pytest.raises(oauth_v2_refresh.RefreshTokenRejectedError):
            await oauth_v2_refresh.refresh_oauth_token(_fake_provider(), 'old-rt')


@pytest.mark.asyncio
async def test_refresh_oauth_token_server_error_is_not_a_rejection():
    """A provider outage must not read as a dead refresh token."""
    with _patch_httpx({'error': 'server_error'}, status_code=503):
        with pytest.raises(ValueError, match='Token refresh failed') as exc_info:
            await oauth_v2_refresh.refresh_oauth_token(_fake_provider(), 'old-rt')
    assert not isinstance(exc_info.value, oauth_v2_refresh.RefreshTokenRejectedError)


@pytest.mark.asyncio
async def test_make_refresh_callback_delegates(jwt_svc):
    provider = _fake_provider()
    token_response = {'access_token': 'at', 'refresh_token': 'rt', 'expires_in': 3600}
    with _patch_httpx(token_response):
        cb = oauth_v2_refresh.make_refresh_callback(provider)
        result = await cb('old-rt', None, None)
    assert result is not None
    assert result['access_token'] == 'at'


# ── get_token_url / get_permitted_drift_seconds ─────────────────────────


def test_get_token_url_oauth2():
    provider = _fake_provider(token_url='https://example.com/token')
    assert oauth_v2_refresh.get_token_url(provider) == 'https://example.com/token'


def test_get_token_url_none_for_password_provider():
    provider = MagicMock(spec=AuthProvider)
    provider.details = PasswordProviderDetails()
    assert oauth_v2_refresh.get_token_url(provider) is None


def test_get_permitted_drift_seconds_oauth2():
    provider = _fake_provider()
    provider.details.permitted_drift_seconds = 42
    assert oauth_v2_refresh.get_permitted_drift_seconds(provider) == 42


def test_get_permitted_drift_seconds_defaults_for_password_provider():
    from storage.auth_provider_details import DEFAULT_PERMITTED_DRIFT_SECONDS

    provider = MagicMock(spec=AuthProvider)
    provider.details = PasswordProviderDetails()
    assert (
        oauth_v2_refresh.get_permitted_drift_seconds(provider)
        == DEFAULT_PERMITTED_DRIFT_SECONDS
    )


# ── compute_cookie_max_age ───────────────────────────────────────────────


def test_compute_cookie_max_age_none_returns_cap():
    assert (
        oauth_v2_refresh.compute_cookie_max_age(None)
        == oauth_v2_refresh.COOKIE_MAX_AGE_CAP_SECONDS
    )


def test_compute_cookie_max_age_future_expiry():
    exp = datetime.now(timezone.utc) + timedelta(days=7)
    age = oauth_v2_refresh.compute_cookie_max_age(exp)
    # ~7 days, well under the 30-day cap.
    assert 6 * 24 * 3600 < age <= 7 * 24 * 3600


def test_compute_cookie_max_age_capped_at_30_days():
    exp = datetime.now(timezone.utc) + timedelta(days=365)
    age = oauth_v2_refresh.compute_cookie_max_age(exp)
    assert age == oauth_v2_refresh.COOKIE_MAX_AGE_CAP_SECONDS


def test_compute_cookie_max_age_naive_datetime_treated_as_utc():
    naive = datetime.utcnow() + timedelta(days=7)
    age = oauth_v2_refresh.compute_cookie_max_age(naive)
    assert 6 * 24 * 3600 < age <= 7 * 24 * 3600


def test_compute_cookie_max_age_past_expiry_returns_cap():
    exp = datetime.now(timezone.utc) - timedelta(hours=1)
    age = oauth_v2_refresh.compute_cookie_max_age(exp)
    assert age == oauth_v2_refresh.COOKIE_MAX_AGE_CAP_SECONDS


# ── cookie payload roundtrip ─────────────────────────────────────────────


def test_cookie_payload_roundtrip(jwt_svc):
    with patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc):
        ate = datetime.now(timezone.utc) + timedelta(hours=1)
        payload = oauth_v2_refresh.create_oauth_v2_cookie_payload(
            'user-123', ate, accepted_tos=True, idp_provider_id=3
        )
        signed = oauth_v2_refresh.sign_oauth_v2_cookie(payload, max_age_seconds=3600)
        decoded = jwt_svc.verify_jws_token(signed, audience=JwtAudience.SESSION)
    assert decoded['user_id'] == 'user-123'
    assert decoded['accepted_tos'] is True
    assert decoded['access_token_expires_at'] is not None
    assert decoded['idp_provider_id'] == 3


def test_cookie_payload_none_expiry(jwt_svc):
    with patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc):
        payload = oauth_v2_refresh.create_oauth_v2_cookie_payload(
            'user-123', None, accepted_tos=False, idp_provider_id=None
        )
        signed = oauth_v2_refresh.sign_oauth_v2_cookie(payload, max_age_seconds=3600)
        decoded = jwt_svc.verify_jws_token(signed, audience=JwtAudience.SESSION)
    assert decoded['access_token_expires_at'] is None
    assert decoded['accepted_tos'] is False
    # Key always present (even None) so decoders can tell this apart from a
    # pre-idp_provider_id legacy cookie, where the key is absent entirely.
    assert 'idp_provider_id' in decoded
    assert decoded['idp_provider_id'] is None


def _gitlab_provider(*, token_url=None, authorization_url=None) -> AuthProvider:
    return AuthProvider(
        title='GitLab',
        details=OAuthProviderDetails(
            provider_type=ProviderType.GITLAB,
            client_id='cid',
            token_url=token_url,
            authorization_url=authorization_url,
        ),
    )


@pytest.mark.parametrize(
    ('token_url', 'authorization_url', 'base_url', 'host'),
    [
        (
            'https://gitlab.example.com/oauth/token',
            None,
            'https://gitlab.example.com',
            'gitlab.example.com',
        ),
        (
            None,
            'http://gitlab.example.com:8080/oauth/authorize',
            'http://gitlab.example.com:8080',
            'gitlab.example.com:8080',
        ),
        (
            'https://example.com/gitlab/oauth/token',
            None,
            'https://example.com/gitlab',
            'example.com/gitlab',
        ),
        (None, None, None, None),
        ('not-a-url', None, None, None),
        ('https://example.com/token', 'https://example.com/auth', None, None),
    ],
)
def test_gitlab_base_url_and_host_come_from_the_oauth_endpoints(
    token_url, authorization_url, base_url, host
):
    provider = _gitlab_provider(
        token_url=token_url, authorization_url=authorization_url
    )

    assert oauth_v2_refresh.get_gitlab_base_url(provider) == base_url
    assert oauth_v2_refresh.get_gitlab_host(provider) == host


def test_a_non_oauth_provider_has_no_gitlab_base_url():
    provider = AuthProvider(title='Password', details=PasswordProviderDetails())

    assert oauth_v2_refresh.get_gitlab_base_url(provider) is None
    assert oauth_v2_refresh.get_gitlab_host(provider) is None


def _github_provider(*, token_url=None, authorization_url=None) -> AuthProvider:
    return AuthProvider(
        title='GitHub',
        details=OAuthProviderDetails(
            provider_type=ProviderType.GITHUB,
            client_id='cid',
            token_url=token_url,
            authorization_url=authorization_url,
        ),
    )


@pytest.mark.parametrize(
    ('token_url', 'authorization_url', 'host'),
    [
        ('https://github.com/login/oauth/access_token', None, 'github.com'),
        (None, 'https://github.com/login/oauth/authorize', 'github.com'),
        (
            'https://ghe.example.com/login/oauth/access_token',
            'https://ghe.example.com/login/oauth/authorize',
            'ghe.example.com',
        ),
        (
            None,
            'https://ghe.example.com:8443/login/oauth/authorize',
            'ghe.example.com:8443',
        ),
        (None, None, None),
        ('https://example.com/token', 'https://example.com/auth', None),
    ],
)
def test_github_host_comes_from_the_oauth_endpoints(token_url, authorization_url, host):
    provider = _github_provider(
        token_url=token_url, authorization_url=authorization_url
    )

    assert oauth_v2_refresh.get_github_host(provider) == host
    assert oauth_v2_refresh.get_provider_host(provider) == host


def test_provider_host_is_none_for_a_provider_that_cannot_be_self_hosted():
    provider = AuthProvider(
        title='Bitbucket',
        details=OAuthProviderDetails(
            provider_type=ProviderType.BITBUCKET,
            client_id='cid',
            token_url='https://bitbucket.org/site/oauth2/access_token',
        ),
    )

    assert oauth_v2_refresh.get_provider_host(provider) is None


def test_provider_host_delegates_to_gitlab():
    provider = _gitlab_provider(token_url='https://gitlab.example.com/oauth/token')

    assert oauth_v2_refresh.get_provider_host(provider) == 'gitlab.example.com'


def test_a_non_oauth_provider_has_no_provider_host():
    provider = AuthProvider(title='Password', details=PasswordProviderDetails())

    assert oauth_v2_refresh.get_github_host(provider) is None
    assert oauth_v2_refresh.get_provider_host(provider) is None
