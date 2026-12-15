from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import SecretStr

from openhands.app_server.user_auth.user_auth import AuthType
from server.auth.auth_error import (
    AuthError,
    BearerTokenError,
    CookieError,
    ExpiredError,
    NoCredentialsError,
    TokenRefreshError,
)
from server.auth.saas_user_auth import SaasUserAuth
from server.middleware import SetAuthCookieMiddleware
from server.routes.auth import logout


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'cookie', ['', 'keycloak_auth=expired', 'openhands_auth=expired']
)
async def test_logout_clears_cookies_without_valid_credentials(cookie):
    request = Request(
        {
            'type': 'http',
            'method': 'POST',
            'path': '/api/logout',
            'headers': [(b'cookie', cookie.encode())],
        }
    )
    with patch('server.routes.auth.get_user_auth', side_effect=NoCredentialsError):
        response = await SetAuthCookieMiddleware()(request, logout)

    assert response.status_code == 200
    cookies = response.headers.getlist('set-cookie')
    for name in ('keycloak_auth', 'openhands_auth'):
        assert any(c.startswith(f'{name}=') and 'Max-Age=0' in c for c in cookies)


@pytest.mark.asyncio
@pytest.mark.parametrize('oauth_v2_cookie', [False, True])
async def test_logout_does_not_restore_a_refreshed_cookie(oauth_v2_cookie):
    cookie_name = 'openhands_auth' if oauth_v2_cookie else 'keycloak_auth'
    request = Request(
        {
            'type': 'http',
            'method': 'POST',
            'path': '/api/logout',
            'headers': [(b'cookie', f'{cookie_name}=valid'.encode())],
        }
    )
    user_auth = MagicMock(spec=SaasUserAuth)
    user_auth.auth_type = AuthType.COOKIE
    user_auth.refreshed = True
    user_auth.oauth_v2_cookie = oauth_v2_cookie
    user_auth.refresh_token = SecretStr('cookie-refresh-token')
    user_auth.get_user_id = AsyncMock(return_value=None)
    request.state.user_auth = user_auth

    with (
        _mock_jwt_decode(),
        patch('server.routes.auth.get_user_auth', return_value=user_auth),
        patch('server.routes.auth.token_manager.logout', new=AsyncMock()) as revoke,
        patch('server.middleware.set_response_cookie') as set_cookie,
        patch('server.middleware._set_oauth_v2_cookie') as set_v2_cookie,
    ):
        response = await SetAuthCookieMiddleware()(request, logout)

    assert response.status_code == 200
    revoke.assert_awaited_once_with('cookie-refresh-token')
    set_cookie.assert_not_called()
    set_v2_cookie.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['/api/settings', '/api/logout/other'])
async def test_logout_exception_keeps_other_routes_protected(path):
    request = Request({'type': 'http', 'method': 'POST', 'path': path, 'headers': []})
    call_next = AsyncMock()
    response = await SetAuthCookieMiddleware()(request, call_next)
    assert response.status_code == 401
    call_next.assert_not_awaited()


@contextmanager
def _mock_jwt_decode(accepted_tos: bool = True):
    """Patch get_jwt_service so verify_jws_token returns a controlled payload."""
    mock_svc = MagicMock()
    mock_svc.verify_jws_token.return_value = {'accepted_tos': accepted_tos}
    with patch('storage.encrypt_utils.get_jwt_service', return_value=mock_svc):
        yield mock_svc


@pytest.fixture
def middleware():
    return SetAuthCookieMiddleware()


@pytest.fixture
def mock_request():
    request = MagicMock(spec=Request)
    request.cookies = {}
    return request


@pytest.fixture
def mock_response():
    return MagicMock(spec=Response)


@pytest.mark.asyncio
async def test_middleware_no_cookie(middleware, mock_request, mock_response):
    """Test middleware when no auth cookie is present."""
    mock_request.cookies = {}
    mock_call_next = AsyncMock(return_value=mock_response)

    # Mock the request URL to have hostname 'localhost' and path that doesn't start with /api
    mock_request.url = MagicMock()
    mock_request.url.hostname = 'localhost'
    mock_request.url.path = '/some/non-api/path'

    result = await middleware(mock_request, mock_call_next)

    assert result == mock_response
    mock_call_next.assert_called_once_with(mock_request)


@pytest.mark.asyncio
async def test_middleware_with_cookie_no_refresh(
    middleware, mock_request, mock_response
):
    """Test middleware when auth cookie is present but no refresh occurred."""
    with _mock_jwt_decode():
        mock_request.cookies = {'keycloak_auth': 'test_cookie'}
        mock_call_next = AsyncMock(return_value=mock_response)

        mock_user_auth = MagicMock(spec=SaasUserAuth)
        mock_user_auth.refreshed = False
        mock_user_auth.auth_type = AuthType.COOKIE
        mock_user_auth.oauth_v2_cookie = False

        with patch(
            'server.middleware.SetAuthCookieMiddleware._get_user_auth',
            return_value=mock_user_auth,
        ):
            result = await middleware(mock_request, mock_call_next)

            assert result == mock_response
            mock_call_next.assert_called_once_with(mock_request)
            mock_response.set_cookie.assert_not_called()


@pytest.mark.asyncio
async def test_middleware_with_cookie_and_refresh(
    middleware, mock_request, mock_response
):
    """Test middleware when auth cookie is present and refresh occurred."""
    with _mock_jwt_decode():
        mock_request.cookies = {'keycloak_auth': 'test_cookie'}
        mock_call_next = AsyncMock(return_value=mock_response)

        mock_user_auth = MagicMock(spec=SaasUserAuth)
        mock_user_auth.refreshed = True
        mock_user_auth.access_token = SecretStr('new_access_token')
        mock_user_auth.refresh_token = SecretStr('new_refresh_token')
        mock_user_auth.accepted_tos = True
        mock_user_auth.auth_type = AuthType.COOKIE
        mock_user_auth.oauth_v2_cookie = False

        with (
            patch(
                'server.middleware.SetAuthCookieMiddleware._get_user_auth',
                return_value=mock_user_auth,
            ),
            patch('server.middleware.set_response_cookie') as mock_set_cookie,
        ):
            result = await middleware(mock_request, mock_call_next)

            assert result == mock_response
            mock_call_next.assert_called_once_with(mock_request)
            mock_set_cookie.assert_called_once_with(
                request=mock_request,
                response=mock_response,
                keycloak_access_token='new_access_token',
                keycloak_refresh_token='new_refresh_token',
                secure=True,
                accepted_tos=True,
            )


@pytest.mark.asyncio
async def test_middleware_with_api_key_cookie_only(
    middleware, mock_request, mock_response
):
    """A request authenticated solely via the api_key cookie must not be treated as unauthenticated.

    The middleware's _check_tos would otherwise raise NoCredentialsError
    when the only credential on the request is the new ``api_key`` cookie.
    """
    mock_request.cookies = {'api_key': 'test_api_key'}
    mock_request.headers = {}
    mock_request.url = MagicMock()
    mock_request.url.hostname = 'localhost'
    mock_request.url.path = '/api/some/endpoint'
    mock_call_next = AsyncMock(return_value=mock_response)

    result = await middleware(mock_request, mock_call_next)

    assert result == mock_response
    mock_call_next.assert_called_once_with(mock_request)


CALLBACK_KEY_ALLOWED = [
    ('GET', '/api/keys/llm/managed/current'),
    ('GET', '/api/customer-gateway/token'),
    ('GET', '/api/v1/sandboxes/sbx-1/settings/secrets'),
    ('GET', '/api/v1/sandboxes/sbx-1/settings/secrets/GITLAB_TOKEN'),
    ('GET', '/api/v1/sandboxes/sbx-1/credential-bindings/CODEX_AUTH_JSON'),
    ('PUT', '/api/v1/sandboxes/sbx-1/credential-bindings/CODEX_AUTH_JSON'),
]

CALLBACK_KEY_REFUSED = [
    # Same paths, wrong method.
    ('POST', '/api/keys/llm/managed/current'),
    ('DELETE', '/api/v1/sandboxes/sbx-1/settings/secrets'),
    ('POST', '/api/v1/sandboxes/sbx-1/credential-bindings/CODEX_AUTH_JSON'),
    ('DELETE', '/api/v1/sandboxes/sbx-1/credential-bindings/CODEX_AUTH_JSON'),
    # Routes a sandbox must not reach with the callback key.
    ('GET', '/api/some/endpoint'),
    ('GET', '/api/keys'),
    ('POST', '/api/keys'),
    ('GET', '/api/user/info'),
    ('GET', '/api/organizations'),
    ('GET', '/api/v1/users/me'),
    ('GET', '/api/v1/sandboxes'),
    ('POST', '/api/v1/sandboxes'),
    ('GET', '/api/v1/secrets'),
    ('GET', '/api/v1/app-conversations'),
    ('GET', '/api/v1/sandboxes/sbx-1'),
    ('GET', '/api/v1/sandboxes/sbx-1/credential-bindings/OTHER_SECRET'),
    ('GET', '/mcp/mcp'),
    # Path tricks around the allowed routes.
    ('GET', '/api/keys/llm/managed/current/extra'),
    ('GET', '/api/keys/llm/managed/current2'),
    ('GET', '/api/v1/sandboxes//settings/secrets'),
    ('GET', '/api/v1/sandboxes/sbx-1/other/settings/secrets'),
    ('GET', '/api/v1/sandboxes/sbx-1/settings/secrets/a/b'),
    ('GET', '/api/v1/sandboxes/sbx-1/settings/secrets/'),
]


def _callback_key_request(mock_request, method, path):
    mock_request.cookies = {}
    mock_request.headers = {'X-Callback-Key': 'sandbox-callback-key'}
    mock_request.method = method
    mock_request.url = MagicMock()
    mock_request.url.hostname = 'localhost'
    mock_request.url.path = path
    return mock_request


@pytest.mark.asyncio
@pytest.mark.parametrize('method,path', CALLBACK_KEY_ALLOWED)
async def test_middleware_lets_a_callback_key_reach_the_sandbox_routes(
    middleware, mock_request, mock_response, method, path
):
    """X-Callback-Key alone passes _check_tos on a sandbox route; the route authenticates."""
    request = _callback_key_request(mock_request, method, path)
    mock_call_next = AsyncMock(return_value=mock_response)

    result = await middleware(request, mock_call_next)

    assert result == mock_response
    mock_call_next.assert_called_once_with(request)


@pytest.mark.asyncio
@pytest.mark.parametrize('method,path', CALLBACK_KEY_REFUSED)
async def test_middleware_refuses_a_callback_key_everywhere_else(
    middleware, mock_request, method, path
):
    """A leaked callback key gets no further than the credentials check off those routes."""
    request = _callback_key_request(mock_request, method, path)
    mock_call_next = AsyncMock()

    result = await middleware(request, mock_call_next)

    assert result.status_code == 401
    mock_call_next.assert_not_called()


@pytest.mark.asyncio
async def test_a_callback_key_does_not_stand_in_for_another_credential(
    middleware, mock_request, mock_response
):
    """Off the allowed routes the callback key is ignored, so another credential still works."""
    request = _callback_key_request(mock_request, 'GET', '/api/some/endpoint')
    request.headers = {
        'X-Callback-Key': 'sandbox-callback-key',
        'Authorization': 'Bearer user-api-key',
    }
    mock_call_next = AsyncMock(return_value=mock_response)

    result = await middleware(request, mock_call_next)

    assert result == mock_response


@pytest.mark.asyncio
async def test_callback_key_does_not_authenticate_a_user(middleware, mock_request):
    """The header only gets past the credential check; it never becomes user auth."""
    from server.auth.saas_user_auth import get_api_key_from_header

    request = Request(
        {
            'type': 'http',
            'method': 'GET',
            'path': '/api/keys',
            'headers': [(b'x-callback-key', b'sandbox-callback-key')],
        }
    )

    assert get_api_key_from_header(request) is None


@pytest.mark.asyncio
async def test_middleware_no_auth_at_all(middleware, mock_request):
    """Without any credential source the middleware should still surface NoCredentialsError."""
    mock_request.cookies = {}
    mock_request.headers = {}
    mock_request.url = MagicMock()
    mock_request.url.hostname = 'localhost'
    mock_request.url.path = '/api/some/endpoint'
    mock_call_next = AsyncMock(return_value=MagicMock(spec=Response))

    result = await middleware(mock_request, mock_call_next)

    assert isinstance(result, JSONResponse)
    assert result.status_code == status.HTTP_401_UNAUTHORIZED


def decode_body(body: bytes | memoryview):
    if isinstance(body, memoryview):
        return body.tobytes().decode()
    else:
        return body.decode()


@pytest.mark.asyncio
async def test_middleware_with_no_auth_provided_error(middleware, mock_request):
    """Test middleware when NoCredentialsError is raised."""
    with _mock_jwt_decode():
        mock_request.cookies = {'keycloak_auth': 'test_cookie'}
        mock_call_next = AsyncMock(side_effect=NoCredentialsError())

        result = await middleware(mock_request, mock_call_next)

        assert isinstance(result, JSONResponse)
        assert result.status_code == status.HTTP_401_UNAUTHORIZED
        assert 'error' in decode_body(result.body)
        assert decode_body(result.body).find('NoCredentialsError') > 0
        # Cookie should not be deleted for NoCredentialsError
        assert 'set-cookie' not in result.headers


@pytest.mark.asyncio
async def test_middleware_with_expired_auth_cookie(middleware, mock_request):
    """Test middleware when ExpiredError is raised due to an expired authentication cookie."""
    with _mock_jwt_decode():
        mock_request.cookies = {'keycloak_auth': 'test_cookie'}
        mock_call_next = AsyncMock(
            side_effect=ExpiredError('Authentication token has expired')
        )

        with patch('server.middleware.logger') as mock_logger:
            result = await middleware(mock_request, mock_call_next)

            assert isinstance(result, JSONResponse)
            assert result.status_code == status.HTTP_401_UNAUTHORIZED
            assert 'error' in decode_body(result.body)
            assert decode_body(result.body).find('Authentication token has expired') > 0
            # Cookie should be deleted for ExpiredError as it's now handled as a general AuthError
            assert 'set-cookie' in result.headers
            # Logger should be called for ExpiredError
            mock_logger.warning.assert_called_once()


@pytest.mark.asyncio
async def test_middleware_with_cookie_error(middleware, mock_request):
    """Test middleware when CookieError is raised."""
    with _mock_jwt_decode():
        mock_request.cookies = {'keycloak_auth': 'test_cookie'}
        mock_call_next = AsyncMock(side_effect=CookieError('Invalid cookie'))

        result = await middleware(mock_request, mock_call_next)

        assert isinstance(result, JSONResponse)
        assert result.status_code == status.HTTP_401_UNAUTHORIZED
        assert 'error' in decode_body(result.body)
        assert decode_body(result.body).find('Invalid cookie') > 0
        # Cookie should be deleted for CookieError
        assert 'set-cookie' in result.headers


@pytest.mark.asyncio
async def test_middleware_transient_refresh_error_preserves_cookie(
    middleware, mock_request
):
    with _mock_jwt_decode():
        mock_request.cookies = {'keycloak_auth': 'test_cookie'}
        mock_call_next = AsyncMock(
            side_effect=TokenRefreshError(
                'Authentication service temporarily unavailable'
            )
        )

        with patch.object(middleware, '_logout', new=AsyncMock()) as mock_logout:
            result = await middleware(mock_request, mock_call_next)

    assert isinstance(result, JSONResponse)
    assert result.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert 'set-cookie' not in result.headers
    mock_logout.assert_not_called()


@pytest.mark.asyncio
async def test_middleware_with_other_auth_error(middleware, mock_request):
    """Test middleware when another AuthError is raised."""
    with _mock_jwt_decode():
        mock_request.cookies = {'keycloak_auth': 'test_cookie'}
        mock_call_next = AsyncMock(side_effect=AuthError('General auth error'))

        with patch('server.middleware.logger') as mock_logger:
            result = await middleware(mock_request, mock_call_next)

            assert isinstance(result, JSONResponse)
            assert result.status_code == status.HTTP_401_UNAUTHORIZED
            assert 'error' in decode_body(result.body)
            assert decode_body(result.body).find('General auth error') > 0
            # Cookie should be deleted for any AuthError
            assert 'set-cookie' in result.headers
            # Logger should be called for non-NoCredentialsError
            mock_logger.warning.assert_called_once()


@pytest.mark.asyncio
async def test_middleware_bearer_only_auth_error_does_not_revoke_offline_token(
    middleware, mock_request
):
    """Bearer-only auth failures must not revoke the offline session.

    A bearer-only request whose route handler raises ``BearerTokenError``
    must NOT trigger a Keycloak logout — that would revoke the user's
    offline session and brick every API key minted for them. The cookie
    deletion side effect also must not happen because there was no
    cookie.
    """
    mock_request.cookies = {}  # bearer-only: no keycloak_auth cookie
    mock_call_next = AsyncMock(
        side_effect=BearerTokenError('refresh failed transiently')
    )

    with patch.object(middleware, '_logout', new=AsyncMock()) as mock_logout:
        result = await middleware(mock_request, mock_call_next)

    # _logout must not be called for bearer-only failures.
    mock_logout.assert_not_called()

    assert isinstance(result, JSONResponse)
    assert result.status_code == status.HTTP_401_UNAUTHORIZED
    # There was no cookie, so we must not emit a Set-Cookie header.
    assert 'set-cookie' not in result.headers


@pytest.mark.asyncio
async def test_middleware_cookie_auth_error_still_triggers_logout(
    middleware, mock_request
):
    """Cookie-bearing requests that fail auth still log out at Keycloak.

    That's the legitimate cookie-session-going-bad case the middleware
    was designed for, and the new bearer guard must not break it.
    """
    with _mock_jwt_decode():
        mock_request.cookies = {'keycloak_auth': 'test_cookie'}
        mock_call_next = AsyncMock(side_effect=AuthError('General auth error'))

        with patch.object(middleware, '_logout', new=AsyncMock()) as mock_logout:
            result = await middleware(mock_request, mock_call_next)

        mock_logout.assert_awaited_once_with(mock_request)
        assert isinstance(result, JSONResponse)
        assert result.status_code == status.HTTP_401_UNAUTHORIZED
        # Cookie must still be deleted.
        assert 'set-cookie' in result.headers


@pytest.mark.asyncio
async def test_logout_skips_keycloak_for_bearer_auth():
    """``_logout`` must skip Keycloak when the resolved auth is bearer.

    Defense-in-depth: even if ``_logout`` is reached for a bearer-auth
    user (e.g., from a future call site), the offline_token must not be
    revoked. Only ``AuthType.COOKIE`` sessions get logged out at
    Keycloak.
    """
    middleware = SetAuthCookieMiddleware()
    mock_request = MagicMock(spec=Request)
    mock_request.cookies = {}

    bearer_user_auth = MagicMock(spec=SaasUserAuth)
    bearer_user_auth.auth_type = AuthType.BEARER
    bearer_user_auth.refresh_token = SecretStr('the-users-offline-token')

    with (
        patch(
            'server.middleware.get_user_auth',
            new=AsyncMock(return_value=bearer_user_auth),
        ),
        patch(
            'server.middleware.token_manager.logout', new=AsyncMock()
        ) as mock_kc_logout,
    ):
        await middleware._logout(mock_request)

    mock_kc_logout.assert_not_called()


@pytest.mark.asyncio
async def test_logout_invokes_keycloak_for_cookie_auth():
    """Cookie auth must still terminate the Keycloak session.

    This is the path the middleware was originally written for; the new
    bearer-vs-cookie guard inside ``_logout`` must not regress it.
    """
    middleware = SetAuthCookieMiddleware()
    mock_request = MagicMock(spec=Request)
    mock_request.cookies = {'keycloak_auth': 'test_cookie'}

    cookie_user_auth = MagicMock(spec=SaasUserAuth)
    cookie_user_auth.auth_type = AuthType.COOKIE
    cookie_user_auth.refresh_token = SecretStr('cookie-refresh-token')
    cookie_user_auth.oauth_v2_cookie = False

    with (
        patch(
            'server.middleware.get_user_auth',
            new=AsyncMock(return_value=cookie_user_auth),
        ),
        patch(
            'server.middleware.token_manager.logout', new=AsyncMock()
        ) as mock_kc_logout,
    ):
        await middleware._logout(mock_request)

    mock_kc_logout.assert_awaited_once_with('cookie-refresh-token')


@pytest.mark.asyncio
async def test_middleware_ignores_email_resend_path(
    middleware, mock_request, mock_response
):
    """Test middleware ignores /api/email/resend path and doesn't require authentication."""
    # Arrange
    mock_request.cookies = {}
    mock_request.url = MagicMock()
    mock_request.url.hostname = 'localhost'
    mock_request.url.path = '/api/email/resend'
    mock_call_next = AsyncMock(return_value=mock_response)

    # Act
    result = await middleware(mock_request, mock_call_next)

    # Assert
    assert result == mock_response
    mock_call_next.assert_called_once_with(mock_request)
    # Should not raise NoCredentialsError even without auth cookie


@pytest.mark.asyncio
async def test_middleware_ignores_email_resend_path_no_tos_check(
    middleware, mock_request, mock_response
):
    """Test middleware doesn't check TOS for /api/email/resend path."""
    # Arrange
    mock_request.cookies = {'keycloak_auth': 'test_cookie'}
    mock_request.url = MagicMock()
    mock_request.url.hostname = 'localhost'
    mock_request.url.path = '/api/email/resend'
    mock_call_next = AsyncMock(return_value=mock_response)

    # Even with accepted_tos=False, should not raise TosNotAcceptedError
    with _mock_jwt_decode(accepted_tos=False):
        # Act
        result = await middleware(mock_request, mock_call_next)

        # Assert
        assert result == mock_response
        mock_call_next.assert_called_once_with(mock_request)
        # Should not raise TosNotAcceptedError for this path


@pytest.mark.asyncio
async def test_middleware_skips_webhook_endpoints(
    middleware, mock_request, mock_response
):
    """Test middleware skips webhook endpoints (/api/v1/webhooks/*) and doesn't require auth."""
    # Test various webhook paths
    webhook_paths = [
        '/api/v1/webhooks/events',
        '/api/v1/webhooks/events/123',
        '/api/v1/webhooks/stats',
        '/api/v1/webhooks/parent-conversation',
    ]

    for path in webhook_paths:
        mock_request.cookies = {}
        mock_request.url = MagicMock()
        mock_request.url.hostname = 'localhost'
        mock_request.url.path = path
        mock_call_next = AsyncMock(return_value=mock_response)

        # Act
        result = await middleware(mock_request, mock_call_next)

        # Assert - middleware should skip auth check and call next
        assert result == mock_response
        mock_call_next.assert_called_once_with(mock_request)


@pytest.mark.asyncio
async def test_middleware_skips_webhook_secrets_endpoint(
    middleware, mock_request, mock_response
):
    """Test middleware skips the old /api/v1/webhooks/secrets endpoint."""
    # This was explicitly in ignore_paths but is now handled by the prefix check
    mock_request.cookies = {}
    mock_request.url = MagicMock()
    mock_request.url.hostname = 'localhost'
    mock_request.url.path = '/api/v1/webhooks/secrets'
    mock_call_next = AsyncMock(return_value=mock_response)

    # Act
    result = await middleware(mock_request, mock_call_next)

    # Assert - middleware should skip auth check and call next
    assert result == mock_response
    mock_call_next.assert_called_once_with(mock_request)


@pytest.mark.asyncio
async def test_middleware_does_not_skip_similar_non_webhook_paths(
    middleware, mock_response
):
    """Test middleware does NOT skip paths that start with /api/v1/webhook (without 's')."""
    # These paths should still be processed by the middleware (not skipped)
    # They start with /api so _should_attach returns True, and since there's no auth,
    # middleware should return 401 response (it catches NoCredentialsError internally)
    non_webhook_paths = [
        '/api/v1/webhook/events',
        '/api/v1/webhook/something',
    ]

    for path in non_webhook_paths:
        # Create a fresh mock request for each test
        mock_request = MagicMock(spec=Request)
        mock_request.cookies = {}
        mock_request.url = MagicMock()
        mock_request.url.hostname = 'localhost'
        mock_request.url.path = path
        mock_request.headers = MagicMock()
        mock_request.headers.get = MagicMock(side_effect=lambda k: None)

        # Since these paths start with /api, _should_attach returns True
        # Since there's no auth, middleware catches NoCredentialsError and returns 401
        mock_call_next = AsyncMock()
        result = await middleware(mock_request, mock_call_next)

        # Should return a 401 response, not raise an exception
        assert result.status_code == status.HTTP_401_UNAUTHORIZED
        # Should NOT call next for non-webhook paths when auth is missing
        mock_call_next.assert_not_called()


@pytest.mark.asyncio
async def test_middleware_skips_mcp_oauth_callback(
    middleware, mock_request, mock_response
):
    """The OAuth provider's cross-site redirect carries no session cookie; the
    route validates its own single-use state instead."""
    mock_request.cookies = {}
    mock_request.url = MagicMock()
    mock_request.url.hostname = 'localhost'
    mock_request.url.path = '/api/v1/mcp/oauth/callback'
    mock_call_next = AsyncMock(return_value=mock_response)

    # Act
    result = await middleware(mock_request, mock_call_next)

    # Assert - middleware should skip auth check and call next
    assert result == mock_response
    mock_call_next.assert_called_once_with(mock_request)


# ── REQUIRE_VERIFIED_EMAILS gating ───────────────────────────────────────


def _unverified_user_auth():
    mock_user_auth = MagicMock(spec=SaasUserAuth)
    mock_user_auth.refreshed = False
    mock_user_auth.auth_type = AuthType.COOKIE
    mock_user_auth.oauth_v2_cookie = False
    mock_user_auth.email_verified = False
    return mock_user_auth


@pytest.mark.asyncio
async def test_middleware_blocks_unverified_email_when_required(
    middleware, mock_request, mock_response
):
    """When ``REQUIRE_VERIFIED_EMAILS`` is true, an unverified user is
    rejected with 403 outside the email/settings/logout/authenticate
    allow-list."""
    with _mock_jwt_decode():
        mock_request.cookies = {'keycloak_auth': 'test_cookie'}
        mock_request.url = MagicMock()
        mock_request.url.hostname = 'localhost'
        mock_request.url.path = '/api/some/endpoint'
        mock_call_next = AsyncMock(return_value=mock_response)

        with (
            patch('server.middleware.REQUIRE_VERIFIED_EMAILS', True),
            patch(
                'server.middleware.SetAuthCookieMiddleware._get_user_auth',
                return_value=_unverified_user_auth(),
            ),
        ):
            result = await middleware(mock_request, mock_call_next)

        assert isinstance(result, JSONResponse)
        assert result.status_code == status.HTTP_403_FORBIDDEN
        assert decode_body(result.body).find('EmailNotVerifiedError') > 0


@pytest.mark.asyncio
async def test_middleware_allows_unverified_email_by_default(
    middleware, mock_request, mock_response
):
    """``REQUIRE_VERIFIED_EMAILS`` defaults to false, so an unverified user
    is not blocked."""
    with _mock_jwt_decode():
        mock_request.cookies = {'keycloak_auth': 'test_cookie'}
        mock_request.url = MagicMock()
        mock_request.url.hostname = 'localhost'
        mock_request.url.path = '/api/some/endpoint'
        mock_call_next = AsyncMock(return_value=mock_response)

        with patch(
            'server.middleware.SetAuthCookieMiddleware._get_user_auth',
            return_value=_unverified_user_auth(),
        ):
            result = await middleware(mock_request, mock_call_next)

        assert result == mock_response


@pytest.mark.asyncio
async def test_middleware_allows_unverified_email_when_disabled_explicitly(
    middleware, mock_request, mock_response
):
    """An explicit ``REQUIRE_VERIFIED_EMAILS = False`` also does not block."""
    with _mock_jwt_decode():
        mock_request.cookies = {'keycloak_auth': 'test_cookie'}
        mock_request.url = MagicMock()
        mock_request.url.hostname = 'localhost'
        mock_request.url.path = '/api/some/endpoint'
        mock_call_next = AsyncMock(return_value=mock_response)

        with (
            patch('server.middleware.REQUIRE_VERIFIED_EMAILS', False),
            patch(
                'server.middleware.SetAuthCookieMiddleware._get_user_auth',
                return_value=_unverified_user_auth(),
            ),
        ):
            result = await middleware(mock_request, mock_call_next)

        assert result == mock_response
