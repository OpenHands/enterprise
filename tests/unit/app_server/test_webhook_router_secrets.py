"""Tests for ``GET /api/v1/webhooks/secrets``, the endpoint ``LookupSecret``s
created for a conversation call from inside the sandbox.

The user context is a stub: resolving a real one needs the SaaS auth stack,
and what is under test here is which lookup a token's payload routes to.
"""

import logging
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from openhands.app_server.event_callback.webhook_router import (
    jwt_dependency,
    router,
)
from openhands.app_server.integrations.provider import ProviderHandler, ProviderToken
from openhands.app_server.integrations.service_types import ProviderType
from openhands.app_server.services.jwt_service import JwtAudience, JwtService
from openhands.app_server.types import SessionExpiredError
from openhands.app_server.user.auth_user_context import AuthUserContext
from openhands.app_server.utils.encryption_key import EncryptionKey
from server.auth.provider_refresh import UNAVAILABLE_MESSAGE, ProviderRefreshUnavailable


class _StubUserContext:
    def __init__(self) -> None:
        self.oauth_values = {7: 'oauth-access-token'}
        self.provider_tokens = {ProviderType.GITHUB: 'github-token'}
        self.latest_token_calls: list[tuple[ProviderType, int | None]] = []

    async def get_named_oauth_secret_value(self, oauth_provider_id: int):
        return self.oauth_values.get(oauth_provider_id)

    async def get_latest_token(
        self, provider_type: ProviderType, git_provider_id: int | None = None
    ):
        self.latest_token_calls.append((provider_type, git_provider_id))
        return self.provider_tokens.get(provider_type)


class _UnavailableUserContext(_StubUserContext):
    async def get_latest_token(self, provider_type, git_provider_id=None):
        raise ProviderRefreshUnavailable(UNAVAILABLE_MESSAGE)


def test_unavailable_provider_is_not_reported_as_missing():
    result = _get(
        {'user_id': 'user-1', 'provider_type': 'bitbucket'}, _UnavailableUserContext()
    )
    assert result.status_code == 503
    assert result.json()['detail'] == UNAVAILABLE_MESSAGE


class _ExpiredSessionUserContext(_StubUserContext):
    async def get_latest_token(
        self, provider_type: ProviderType, git_provider_id: int | None = None
    ):
        raise SessionExpiredError('Your session has expired. Please login again.')


JWT_SERVICE = JwtService([EncryptionKey(key=SecretStr('a' * 32))])


def _lookup_token(payload: dict) -> str:
    return JWT_SERVICE.create_jws_token(
        payload=payload, audience=JwtAudience.SECRET_LOOKUP
    )


def _get(payload: dict | None, context: _StubUserContext | None = None):
    return _get_with_token(None if payload is None else _lookup_token(payload), context)


def _get_with_token(token: str | None, context: _StubUserContext | None = None):
    app = FastAPI()
    app.include_router(router, prefix='/api/v1')
    app.dependency_overrides[jwt_dependency.dependency] = lambda: JWT_SERVICE
    headers = {}
    if token is not None:
        headers['X-Access-Token'] = token
    with (
        patch(
            'openhands.app_server.event_callback.webhook_router._resolve_user_context',
            return_value=context or _StubUserContext(),
        ),
        # The stub's OAuth provider rows are not GitLab ones; the brokered
        # GitLab policy has its own tests (test_gitlab_broker_credentials.py).
        patch(
            'server.gitlab_relay.policy.is_gitlab_oauth_provider',
            new=AsyncMock(return_value=False),
        ),
    ):
        return TestClient(app).get('/api/v1/webhooks/secrets', headers=headers)


def test_oauth_provider_token_returns_the_named_oauth_secret_value():
    response = _get({'user_id': 'user-1', 'oauth_provider_id': 7})

    assert response.status_code == 200
    assert response.text == 'oauth-access-token'


def test_oauth_provider_token_without_a_value_is_not_found():
    response = _get({'user_id': 'user-1', 'oauth_provider_id': 8})

    assert response.status_code == 404


def test_provider_type_token_returns_the_latest_provider_token():
    response = _get({'user_id': 'user-1', 'provider_type': 'github'})

    assert response.status_code == 200
    assert response.text == 'github-token'


def test_expired_user_session_is_unauthorized():
    response = _get(
        {'user_id': 'user-1', 'provider_type': 'github'},
        _ExpiredSessionUserContext(),
    )

    assert response.status_code == 401


@pytest.mark.parametrize(
    'offline_session_lookup',
    [
        pytest.param(
            {'side_effect': SessionExpiredError('Your session has expired.')},
            id='expired',
        ),
        pytest.param({'return_value': None}, id='never-stored'),
    ],
)
def test_provider_token_is_served_without_a_keycloak_offline_session(
    offline_session_lookup: dict,
):
    """An account that only runs automations never signs in, so its Keycloak
    offline session lapses while its stored provider token stays valid."""
    user_auth = AsyncMock()
    user_auth.get_user_id.return_value = 'user-1'
    user_auth.get_provider_tokens.return_value = {
        ProviderType.GITHUB: ProviderToken(token=SecretStr('stored-github-token'))
    }
    service = MagicMock(get_latest_token=AsyncMock(**offline_session_lookup))

    with patch.object(ProviderHandler, 'get_service', return_value=service):
        response = _get(
            {'user_id': 'user-1', 'provider_type': 'github'},
            AuthUserContext(user_auth=user_auth),
        )

    assert response.status_code == 200
    assert response.text == 'stored-github-token'


def test_a_git_provider_id_claim_selects_the_connected_provider():
    context = _StubUserContext()

    response = _get(
        {'user_id': 'user-1', 'provider_type': 'github', 'git_provider_id': 12},
        context,
    )

    assert response.status_code == 200
    assert context.latest_token_calls == [(ProviderType.GITHUB, 12)]


def test_a_token_without_a_git_provider_id_looks_up_by_type_alone():
    context = _StubUserContext()

    _get({'user_id': 'user-1', 'provider_type': 'github'}, context)

    assert context.latest_token_calls == [(ProviderType.GITHUB, None)]


def test_missing_access_token_is_unauthorized():
    assert _get(None).status_code == 401


def test_token_signed_by_a_rotated_out_key_is_unauthorized():
    retired = JwtService([EncryptionKey(key=SecretStr('b' * 32))])
    token = retired.create_jws_token(
        payload={'user_id': 'user-1', 'provider_type': 'github'},
        audience=JwtAudience.SECRET_LOOKUP,
    )

    assert _get_with_token(token).status_code == 401


def test_malformed_access_token_is_unauthorized():
    assert _get_with_token('not-a-jwt').status_code == 401


def test_session_cookie_is_not_a_lookup_token():
    """A signed-in user's ``openhands_auth`` cookie names a user too, but it
    must not be exchangeable for that user's git provider token."""
    cookie = JWT_SERVICE.create_jws_token(
        {'user_id': 'user-1', 'provider_type': 'github'},
        audience=JwtAudience.SESSION,
    )

    assert _get_with_token(cookie).status_code == 401


def test_lookup_token_without_an_audience_is_rejected():
    key_id = JWT_SERVICE.default_key_id
    secret = JWT_SERVICE.get_key(key_id).key.get_secret_value()
    token = jwt.encode(
        {'user_id': 'user-1', 'provider_type': 'github'},
        secret,
        algorithm='HS256',
        headers={'kid': key_id},
    )

    assert _get_with_token(token).status_code == 401


UNAUTHORIZED_LOG = 'webhooks:secret_lookup_unauthorized'


def _unauthorized_logs(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage() == UNAUTHORIZED_LOG]


def _logged_reason(caplog: pytest.LogCaptureFixture) -> logging.LogRecord:
    (record,) = _unauthorized_logs(caplog)
    return record


@pytest.fixture
def capture_logs(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.INFO)
    return caplog


def test_missing_access_token_logs_its_reason(capture_logs):
    _get(None)

    assert _logged_reason(capture_logs).reason == 'missing_access_token'


def test_malformed_access_token_logs_its_reason(capture_logs):
    _get_with_token('not-a-jwt')

    record = _logged_reason(capture_logs)
    assert record.reason == 'malformed_or_unknown_key'
    assert record.error == 'Invalid JWT token format'
    assert 'not-a-jwt' not in capture_logs.text


def test_token_signed_by_a_rotated_out_key_logs_its_reason(capture_logs):
    retired = JwtService([EncryptionKey(key=SecretStr('b' * 32))])
    token = retired.create_jws_token(
        payload={'user_id': 'user-1', 'provider_type': 'github'},
        audience=JwtAudience.SECRET_LOOKUP,
    )

    _get_with_token(token)

    record = _logged_reason(capture_logs)
    assert record.reason == 'malformed_or_unknown_key'
    assert record.error == 'JWT token has an unknown key ID'
    assert token not in capture_logs.text


def test_an_expired_token_logs_that_it_expired(capture_logs):
    token = JWT_SERVICE.create_jws_token(
        payload={'user_id': 'user-1', 'provider_type': 'github'},
        audience=JwtAudience.SECRET_LOOKUP,
        expires_in=timedelta(seconds=-60),
    )

    _get_with_token(token)

    record = _logged_reason(capture_logs)
    assert record.reason == 'verification_failed'
    assert record.token_expired is True
    assert record.token_audience == JwtAudience.SECRET_LOOKUP.value
    assert token not in capture_logs.text


def test_a_token_without_an_audience_logs_that_it_has_none(capture_logs):
    key_id = JWT_SERVICE.default_key_id
    secret = JWT_SERVICE.get_key(key_id).key.get_secret_value()
    token = jwt.encode(
        {'user_id': 'user-1', 'provider_type': 'github', 'iat': 1},
        secret,
        algorithm='HS256',
        headers={'kid': key_id},
    )

    _get_with_token(token)

    record = _logged_reason(capture_logs)
    assert record.reason == 'verification_failed'
    assert record.token_audience is None
    assert record.token_expired is None
    assert record.token_age_seconds > 0
    assert token not in capture_logs.text


def test_a_token_for_another_audience_logs_which_one(capture_logs):
    cookie = JWT_SERVICE.create_jws_token(
        {'user_id': 'user-1', 'provider_type': 'github'},
        audience=JwtAudience.SESSION,
    )

    _get_with_token(cookie)

    record = _logged_reason(capture_logs)
    assert record.reason == 'verification_failed'
    assert record.token_audience == JwtAudience.SESSION.value
    assert 'user-1' not in capture_logs.text


def test_an_expired_user_session_logs_its_reason(capture_logs):
    _get(
        {'user_id': 'user-1', 'provider_type': 'github'},
        _ExpiredSessionUserContext(),
    )

    record = _logged_reason(capture_logs)
    assert record.reason == 'session_expired'
    assert record.user_id == 'user-1'


def test_a_custom_secret_reference_without_an_org_logs_its_reason(capture_logs):
    _get({'user_id': 'user-1', 'secret_name': 'MY_SECRET'})

    record = _logged_reason(capture_logs)
    assert record.reason == 'claims_need_org_reference'
    assert record.user_id == 'user-1'


def test_a_successful_lookup_logs_no_unauthorized_reason(capture_logs):
    assert _get({'user_id': 'user-1', 'provider_type': 'github'}).status_code == 200

    assert _unauthorized_logs(capture_logs) == []
