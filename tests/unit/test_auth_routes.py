import base64
import json
import logging
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import BackgroundTasks, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse, RedirectResponse
from keycloak.exceptions import KeycloakConnectionError
from pydantic import SecretStr

from openhands.app_server.integrations.service_types import ProviderType
from openhands.app_server.services.jwt_service import JwtAudience
from openhands.app_server.user_auth.user_auth import AuthType
from server.auth.auth_error import AuthError, TokenRefreshError
from server.auth.saas_user_auth import SaasUserAuth
from server.auth.terms_of_service import CLOUD_LEGAL_DOCUMENT_VERSIONS
from server.auth.user.default_user_authorizer import DefaultUserAuthorizer
from server.auth.user.user_authorizer import UserAuthorizationResponse, UserAuthorizer
from server.licensing.limits import UserLimitReachedError
from server.routes.auth import (
    _parse_signup_attribution,
    accept_tos,
    authenticate,
    keycloak_callback,
    keycloak_offline_callback,
    logout,
    set_response_cookie,
)
from storage.default_org_service import MembershipOutcome
from storage.instance_settings import InstanceSettings


def create_mock_user_authorizer(success: bool = True, error_detail: str | None = None):
    """Create a mock UserAuthorizer that returns the specified authorization result."""
    mock_authorizer = MagicMock(spec=UserAuthorizer)
    mock_authorizer.authorize_user = AsyncMock(
        return_value=UserAuthorizationResponse(
            success=success, error_detail=error_detail
        )
    )
    return mock_authorizer


@pytest.fixture
def mock_request():
    request = MagicMock(spec=Request)
    request.url = MagicMock()
    request.url.hostname = 'localhost'
    request.url.netloc = 'localhost:8000'
    request.url.path = '/oauth/keycloak/callback'
    request.base_url = 'http://localhost:8000/'
    request.headers = {}
    request.cookies = {}
    return request


@pytest.fixture
def mock_response():
    return MagicMock(spec=Response)


@pytest.fixture
def mock_background_tasks():
    return MagicMock(spec=BackgroundTasks)


def test_set_response_cookie(mock_response, mock_request):
    """Test setting the auth cookie on a response."""
    from openhands.app_server.services.jwt_service import JwtService
    from openhands.app_server.utils.encryption_key import EncryptionKey

    jwt_svc = JwtService(
        keys=[EncryptionKey(kid='test', key=SecretStr('test_secret'), active=True)]
    )

    with (
        patch('storage.encrypt_utils.get_jwt_service', return_value=jwt_svc),
        patch('server.utils.url_utils.get_global_config') as get_global_config,
    ):
        get_global_config.return_value = MagicMock(web_url='https://example.com')

        set_response_cookie(
            request=mock_request,
            response=mock_response,
            keycloak_access_token='test_access_token',
            keycloak_refresh_token='test_refresh_token',
            secure=True,
            accepted_tos=True,
        )

        mock_response.set_cookie.assert_called_once()
        args, kwargs = mock_response.set_cookie.call_args

        assert kwargs['key'] == 'keycloak_auth'
        assert 'value' in kwargs
        assert kwargs['httponly'] is True
        assert kwargs['secure'] is True
        assert kwargs['samesite'] == 'strict'
        assert kwargs['domain'] == 'example.com'

        # Verify the JWT token contains the correct data
        token_data = jwt_svc.verify_jws_token(
            kwargs['value'], audience=JwtAudience.KEYCLOAK_SESSION
        )
        assert token_data['access_token'] == 'test_access_token'
        assert token_data['refresh_token'] == 'test_refresh_token'
        assert token_data['accepted_tos'] is True


@pytest.mark.asyncio
async def test_keycloak_callback_missing_code(mock_request, mock_background_tasks):
    """Test keycloak_callback with missing code."""
    with pytest.raises(HTTPException) as exc_info:
        await keycloak_callback(
            code='',
            state='test_state',
            request=mock_request,
            background_tasks=mock_background_tasks,
            user_authorizer=create_mock_user_authorizer(),
        )

    assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
    assert 'Missing code' in exc_info.value.detail


@pytest.mark.asyncio
async def test_keycloak_callback_token_retrieval_failure(
    mock_request, mock_background_tasks
):
    """Test keycloak_callback when token retrieval fails."""
    get_keycloak_tokens_mock = AsyncMock(return_value=(None, None))
    with patch(
        'server.routes.auth.token_manager.get_keycloak_tokens', get_keycloak_tokens_mock
    ):
        with pytest.raises(HTTPException) as exc_info:
            await keycloak_callback(
                code='test_code',
                state='test_state',
                request=mock_request,
                background_tasks=mock_background_tasks,
                user_authorizer=create_mock_user_authorizer(),
            )

        assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
        assert 'Problem retrieving Keycloak tokens' in exc_info.value.detail
        get_keycloak_tokens_mock.assert_called_once()


@pytest.mark.asyncio
async def test_keycloak_callback_connection_failure_is_retryable(
    mock_request, mock_background_tasks
):
    get_keycloak_tokens_mock = AsyncMock(
        side_effect=KeycloakConnectionError('DNS failure')
    )
    with patch(
        'server.routes.auth.token_manager.get_keycloak_tokens',
        get_keycloak_tokens_mock,
    ):
        with pytest.raises(HTTPException) as exc_info:
            await keycloak_callback(
                code='test_code',
                state='test_state',
                request=mock_request,
                background_tasks=mock_background_tasks,
                user_authorizer=create_mock_user_authorizer(),
            )

    assert exc_info.value.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert exc_info.value.headers == {'Retry-After': '1'}
    assert 'temporarily unavailable' in exc_info.value.detail


@pytest.mark.asyncio
async def test_keycloak_callback_user_not_authorized(
    mock_request, mock_background_tasks, create_keycloak_user_info
):
    """Test keycloak_callback when user authorization fails."""
    with (
        patch('server.routes.auth.token_manager') as mock_token_manager,
        patch('server.routes.auth.UserStore') as mock_user_store,
    ):
        mock_token_manager.get_keycloak_tokens = AsyncMock(
            return_value=('test_access_token', 'test_refresh_token')
        )
        mock_token_manager.get_user_info = AsyncMock(
            return_value=create_keycloak_user_info(
                sub='test_user_id',
                preferred_username='test_user',
                identity_provider='github',
                email_verified=True,
            )
        )
        mock_token_manager.get_idp_token_by_user_id = AsyncMock(
            return_value='stored_access_token'
        )
        mock_token_manager.store_idp_tokens = AsyncMock()

        # Mock the user creation
        mock_user = MagicMock()
        mock_user.id = 'test_user_id'
        mock_user.current_org_id = 'test_org_id'
        mock_user.accepted_tos = None
        mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
        mock_user_store.create_user = AsyncMock(return_value=mock_user)
        mock_user_store.migrate_user = AsyncMock(return_value=mock_user)
        mock_user_store.backfill_contact_name = AsyncMock()
        mock_user_store.backfill_user_email = AsyncMock()
        mock_user_store.grant_super_admin_if_listed = AsyncMock()
        mock_user_store.record_login = AsyncMock()

        # Create mock user authorizer that denies authorization
        mock_authorizer = create_mock_user_authorizer(
            success=False, error_detail='blocked'
        )

        with pytest.raises(HTTPException) as exc_info:
            await keycloak_callback(
                code='test_code',
                state='test_state',
                request=mock_request,
                background_tasks=mock_background_tasks,
                user_authorizer=mock_authorizer,
            )

        assert exc_info.value.status_code == status.HTTP_401_UNAUTHORIZED
        assert exc_info.value.detail == 'blocked'


@pytest.mark.asyncio
async def test_keycloak_callback_refuses_a_disabled_user(
    mock_request, mock_background_tasks, create_keycloak_user_info
):
    """A disabled user is sent to the login page, before any login side effects."""
    # Arrange
    with (
        patch('server.routes.auth.token_manager') as mock_token_manager,
        patch('server.routes.auth.UserStore') as mock_user_store,
        patch(
            'storage.user_store.UserStore.is_user_disabled',
            AsyncMock(return_value=True),
        ),
    ):
        mock_token_manager.get_keycloak_tokens = AsyncMock(
            return_value=('test_access_token', 'test_refresh_token')
        )
        mock_token_manager.get_user_info = AsyncMock(
            return_value=create_keycloak_user_info(
                sub=str(uuid.uuid4()),
                email='disabled@example.com',
                identity_provider='github',
                email_verified=True,
            )
        )
        mock_user_store.record_login = AsyncMock()

        # Act
        result = await keycloak_callback(
            code='test_code',
            state='test_state',
            request=mock_request,
            background_tasks=mock_background_tasks,
            user_authorizer=DefaultUserAuthorizer(prevent_duplicates=False),
        )

    # Assert
    assert isinstance(result, RedirectResponse)
    assert result.status_code == status.HTTP_302_FOUND
    assert (
        result.headers['location']
        == 'http://localhost:8000/login?account_disabled=true'
    )
    assert 'set-cookie' not in result.headers
    mock_user_store.record_login.assert_not_called()


@pytest.mark.asyncio
async def test_keycloak_callback_refuses_a_new_user_past_the_license_limit(
    mock_request, mock_background_tasks, create_keycloak_user_info
):
    """A new user past the seat limit is sent to the login page to read why."""
    # Arrange
    with (
        patch('server.routes.auth.token_manager') as mock_token_manager,
        patch('server.routes.auth.UserStore') as mock_user_store,
        patch(
            'storage.user_store.UserStore.is_user_disabled',
            AsyncMock(return_value=False),
        ),
        patch(
            'server.auth.user.default_user_authorizer.UserAuthorizationStore.get_authorization_type',
            AsyncMock(return_value=None),
        ),
    ):
        mock_token_manager.get_keycloak_tokens = AsyncMock(
            return_value=('test_access_token', 'test_refresh_token')
        )
        mock_token_manager.get_user_info = AsyncMock(
            return_value=create_keycloak_user_info(
                sub=str(uuid.uuid4()),
                email='new@example.com',
                identity_provider='github',
                email_verified=True,
            )
        )
        mock_user_store.record_login = AsyncMock()
        mock_user_store.get_user_by_id = AsyncMock(return_value=None)
        mock_user_store.create_user = AsyncMock(side_effect=UserLimitReachedError(1))

        # Act
        result = await keycloak_callback(
            code='test_code',
            state='test_state',
            request=mock_request,
            background_tasks=mock_background_tasks,
            user_authorizer=DefaultUserAuthorizer(prevent_duplicates=False),
        )

    # Assert
    assert isinstance(result, RedirectResponse)
    assert result.status_code == status.HTTP_302_FOUND
    assert (
        result.headers['location']
        == 'http://localhost:8000/login?user_limit_reached=true'
    )
    assert 'set-cookie' not in result.headers
    mock_user_store.record_login.assert_not_called()


@pytest.mark.asyncio
async def test_keycloak_callback_success_with_valid_offline_token(
    mock_request, mock_background_tasks, create_keycloak_user_info
):
    """Test successful keycloak_callback with valid offline token."""
    mock_analytics = MagicMock()
    mock_org = MagicMock()
    mock_org.id = 'test_org_id'
    mock_org.name = 'Test Org'

    with (
        patch('server.routes.auth.token_manager') as mock_token_manager,
        patch('server.routes.auth.set_response_cookie') as mock_set_cookie,
        patch('server.routes.auth.UserStore') as mock_user_store,
        patch('server.routes.auth.get_analytics_service', return_value=mock_analytics),
        patch(
            'storage.org_store.OrgStore.get_org_by_id',
            new_callable=AsyncMock,
            return_value=mock_org,
        ),
        patch(
            'storage.org_store.OrgStore.get_orgs_by_ids',
            new_callable=AsyncMock,
            return_value=[mock_org],
        ),
        patch(
            'storage.org_member_store.OrgMemberStore.get_org_members_count',
            new_callable=AsyncMock,
            return_value=1,
        ),
    ):
        # Mock user with accepted_tos and analytics consent
        mock_user = MagicMock()
        mock_user.id = 'test_user_id'
        mock_user.current_org_id = 'test_org_id'
        mock_user.accepted_tos = '2025-01-01'
        mock_user.user_consents_to_analytics = True
        mock_user.org_members = []

        # Setup UserStore mocks
        mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
        mock_user_store.create_user = AsyncMock(return_value=mock_user)
        mock_user_store.migrate_user = AsyncMock(return_value=mock_user)
        mock_user_store.backfill_contact_name = AsyncMock()
        mock_user_store.backfill_user_email = AsyncMock()
        mock_user_store.grant_super_admin_if_listed = AsyncMock()
        mock_user_store.record_login = AsyncMock()

        mock_token_manager.get_keycloak_tokens = AsyncMock(
            return_value=('test_access_token', 'test_refresh_token')
        )
        mock_token_manager.get_user_info = AsyncMock(
            return_value=create_keycloak_user_info(
                sub='test_user_id',
                preferred_username='test_user',
                identity_provider='github',
                email_verified=True,
            )
        )
        mock_token_manager.get_idp_token_by_user_id = AsyncMock(
            return_value='stored_access_token'
        )
        mock_token_manager.store_idp_tokens = AsyncMock()
        mock_token_manager.validate_offline_token = AsyncMock(return_value=True)

        result = await keycloak_callback(
            code='test_code',
            state='test_state',
            request=mock_request,
            background_tasks=mock_background_tasks,
            user_authorizer=create_mock_user_authorizer(),
        )

        assert isinstance(result, RedirectResponse)
        assert result.status_code == 302
        assert result.headers['location'] == 'test_state'

        mock_token_manager.store_idp_tokens.assert_called_once_with(
            ProviderType.GITHUB, 'test_user_id', 'test_access_token'
        )
        mock_set_cookie.assert_called_once_with(
            request=mock_request,
            response=result,
            keycloak_access_token='test_access_token',
            keycloak_refresh_token='test_refresh_token',
            secure=False,
            accepted_tos=True,
        )

        # Verify background task was scheduled and execute it to test analytics
        mock_background_tasks.add_task.assert_called_once()
        background_fn = mock_background_tasks.add_task.call_args[0][0]
        background_kwargs = mock_background_tasks.add_task.call_args[1]

        # Execute the background function to verify analytics logic
        await background_fn(**background_kwargs)

        # Verify analytics service was called correctly
        mock_analytics.identify_user.assert_called_once()
        identify_kwargs = mock_analytics.identify_user.call_args.kwargs
        assert identify_kwargs['ctx'].user_id == 'test_user_id'
        assert identify_kwargs['ctx'].consented is True
        assert identify_kwargs['idp'] == 'github'

        mock_analytics.track_user_logged_in.assert_called_once()
        track_kwargs = mock_analytics.track_user_logged_in.call_args.kwargs
        assert track_kwargs['ctx'].user_id == 'test_user_id'
        assert track_kwargs['ctx'].org_id == 'test_org_id'
        assert track_kwargs['ctx'].consented is True
        assert track_kwargs['idp'] == 'github'


@pytest.mark.asyncio
async def test_keycloak_callback_idp_token_store_failure_logs_out(
    mock_request, mock_background_tasks, create_keycloak_user_info
):
    """A failing IdP broker-token store logs the user out to retry login.

    Regression test for the production 500s on /oauth/keycloak/callback:
    Keycloak returns 502 from its broker token endpoint when the user's
    stored federated grant is stale (e.g. GitLab ``invalid_grant``), and
    ``store_idp_tokens`` surfaces that as ``httpx.HTTPStatusError``.
    OpenHands cannot function without working git-provider tokens, so
    when no previously stored provider tokens are usable either, the
    callback must not 500 (locking the user out on every retry) and must
    not complete a degraded login: it ends the Keycloak session, clears
    the auth cookie, and sends the user back to the login page so the
    next login re-authenticates with the provider.
    """
    mock_analytics = MagicMock()
    mock_org = MagicMock()
    mock_org.id = 'test_org_id'
    mock_org.name = 'Test Org'

    with (
        patch('server.routes.auth.token_manager') as mock_token_manager,
        patch('server.routes.auth.set_response_cookie'),
        patch('server.routes.auth.UserStore') as mock_user_store,
        patch('server.routes.auth.get_analytics_service', return_value=mock_analytics),
        patch(
            'storage.org_store.OrgStore.get_org_by_id',
            new_callable=AsyncMock,
            return_value=mock_org,
        ),
        patch(
            'storage.org_store.OrgStore.get_orgs_by_ids',
            new_callable=AsyncMock,
            return_value=[mock_org],
        ),
        patch(
            'storage.org_member_store.OrgMemberStore.get_org_members_count',
            new_callable=AsyncMock,
            return_value=1,
        ),
    ):
        mock_user = MagicMock()
        mock_user.id = 'test_user_id'
        mock_user.current_org_id = 'test_org_id'
        mock_user.accepted_tos = '2025-01-01'
        mock_user.user_consents_to_analytics = True
        mock_user.org_members = []

        mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
        mock_user_store.create_user = AsyncMock(return_value=mock_user)
        mock_user_store.migrate_user = AsyncMock(return_value=mock_user)
        mock_user_store.backfill_contact_name = AsyncMock()
        mock_user_store.backfill_user_email = AsyncMock()
        mock_user_store.grant_super_admin_if_listed = AsyncMock()
        mock_user_store.record_login = AsyncMock()

        mock_token_manager.get_keycloak_tokens = AsyncMock(
            return_value=('test_access_token', 'test_refresh_token')
        )
        mock_token_manager.get_user_info = AsyncMock(
            return_value=create_keycloak_user_info(
                sub='test_user_id',
                preferred_username='test_user',
                identity_provider='gitlab',
                email_verified=True,
            )
        )
        broker_request = httpx.Request(
            'GET', 'http://keycloak/realms/allhands/broker/gitlab/token'
        )
        broker_response = httpx.Response(
            502, request=broker_request, text='Bad Gateway'
        )
        mock_token_manager.store_idp_tokens = AsyncMock(
            side_effect=httpx.HTTPStatusError(
                '502 Bad Gateway', request=broker_request, response=broker_response
            )
        )
        mock_token_manager.get_idp_token_by_user_id = AsyncMock(
            side_effect=ValueError('Both Access and Refresh Tokens expired.')
        )
        mock_token_manager.logout = AsyncMock()
        mock_token_manager.validate_offline_token = AsyncMock(return_value=True)

        result = await keycloak_callback(
            code='test_code',
            state='test_state',
            request=mock_request,
            background_tasks=mock_background_tasks,
            user_authorizer=create_mock_user_authorizer(),
        )

        assert isinstance(result, RedirectResponse)
        assert result.status_code == 302
        assert (
            result.headers['location']
            == 'http://localhost:8000/login?git_provider_login_failed=true'
        )
        assert 'keycloak_auth=' in result.headers['set-cookie']
        mock_token_manager.store_idp_tokens.assert_called_once_with(
            ProviderType.GITLAB, 'test_user_id', 'test_access_token'
        )
        mock_token_manager.logout.assert_awaited_once_with('test_refresh_token')


@pytest.mark.asyncio
async def test_keycloak_callback_idp_store_failure_with_valid_stored_tokens_logs_in(
    mock_request, mock_background_tasks, create_keycloak_user_info
):
    """Broker-store failure is tolerated when stored provider tokens work.

    The provider tokens stored by an earlier login refresh directly
    against the provider (``get_idp_token_by_user_id``), independent of
    Keycloak's broker copy. When they are still usable, a failing broker
    re-fetch (e.g. a transient Keycloak 502) must not log the user out:
    the login completes normally.
    """
    mock_analytics = MagicMock()
    mock_org = MagicMock()
    mock_org.id = 'test_org_id'
    mock_org.name = 'Test Org'

    with (
        patch('server.routes.auth.token_manager') as mock_token_manager,
        patch('server.routes.auth.set_response_cookie'),
        patch('server.routes.auth.UserStore') as mock_user_store,
        patch('server.routes.auth.get_analytics_service', return_value=mock_analytics),
        patch(
            'storage.org_store.OrgStore.get_org_by_id',
            new_callable=AsyncMock,
            return_value=mock_org,
        ),
        patch(
            'storage.org_store.OrgStore.get_orgs_by_ids',
            new_callable=AsyncMock,
            return_value=[mock_org],
        ),
        patch(
            'storage.org_member_store.OrgMemberStore.get_org_members_count',
            new_callable=AsyncMock,
            return_value=1,
        ),
    ):
        mock_user = MagicMock()
        mock_user.id = 'test_user_id'
        mock_user.current_org_id = 'test_org_id'
        mock_user.accepted_tos = '2025-01-01'
        mock_user.user_consents_to_analytics = True
        mock_user.org_members = []

        mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
        mock_user_store.create_user = AsyncMock(return_value=mock_user)
        mock_user_store.migrate_user = AsyncMock(return_value=mock_user)
        mock_user_store.backfill_contact_name = AsyncMock()
        mock_user_store.backfill_user_email = AsyncMock()
        mock_user_store.grant_super_admin_if_listed = AsyncMock()
        mock_user_store.record_login = AsyncMock()

        mock_token_manager.get_keycloak_tokens = AsyncMock(
            return_value=('test_access_token', 'test_refresh_token')
        )
        mock_token_manager.get_user_info = AsyncMock(
            return_value=create_keycloak_user_info(
                sub='test_user_id',
                preferred_username='test_user',
                identity_provider='gitlab',
                email_verified=True,
            )
        )
        broker_request = httpx.Request(
            'GET', 'http://keycloak/realms/allhands/broker/gitlab/token'
        )
        broker_response = httpx.Response(
            502, request=broker_request, text='Bad Gateway'
        )
        mock_token_manager.store_idp_tokens = AsyncMock(
            side_effect=httpx.HTTPStatusError(
                '502 Bad Gateway', request=broker_request, response=broker_response
            )
        )
        mock_token_manager.get_idp_token_by_user_id = AsyncMock(
            return_value='stored_gitlab_access_token'
        )
        mock_token_manager.logout = AsyncMock()
        mock_token_manager.validate_offline_token = AsyncMock(return_value=True)

        result = await keycloak_callback(
            code='test_code',
            state='test_state',
            request=mock_request,
            background_tasks=mock_background_tasks,
            user_authorizer=create_mock_user_authorizer(),
        )

        assert isinstance(result, RedirectResponse)
        assert result.status_code == 302
        assert result.headers['location'] == 'test_state'
        mock_token_manager.store_idp_tokens.assert_called_once_with(
            ProviderType.GITLAB, 'test_user_id', 'test_access_token'
        )
        mock_token_manager.logout.assert_not_awaited()


@pytest.mark.asyncio
async def test_keycloak_callback_returns_first_super_admin_to_unfinished_install_wizard(
    mock_request, mock_background_tasks, create_keycloak_user_info, async_session_maker
):
    """A returning first Super Admin who left the wizard unfinished goes back to it."""
    # Arrange
    user_id = str(uuid.uuid4())
    async with async_session_maker() as session:
        session.add(InstanceSettings(id=1, setup_user_id=uuid.UUID(user_id)))
        await session.commit()
    mock_user = MagicMock()
    mock_user.id = user_id
    mock_user.current_org_id = user_id
    mock_user.accepted_tos = '2025-01-01'
    mock_user.user_consents_to_analytics = True

    with (
        patch('server.routes.auth.ENABLE_SUPER_ADMIN', True),
        patch('server.routes.auth.a_session_maker', async_session_maker),
        patch('server.routes.auth.token_manager') as mock_token_manager,
        patch('server.routes.auth.set_response_cookie'),
        patch('server.routes.auth.UserStore') as mock_user_store,
        patch('server.routes.auth.get_analytics_service', return_value=None),
    ):
        mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
        mock_user_store.backfill_contact_name = AsyncMock()
        mock_user_store.backfill_user_email = AsyncMock()
        mock_user_store.grant_super_admin_if_listed = AsyncMock()
        mock_user_store.record_login = AsyncMock()
        mock_token_manager.get_keycloak_tokens = AsyncMock(
            return_value=('test_access_token', 'test_refresh_token')
        )
        mock_token_manager.get_user_info = AsyncMock(
            return_value=create_keycloak_user_info(
                sub=user_id,
                preferred_username='first_admin',
                identity_provider='github',
                email_verified=True,
            )
        )
        mock_token_manager.get_idp_token_by_user_id = AsyncMock(
            return_value='stored_access_token'
        )
        mock_token_manager.store_idp_tokens = AsyncMock()
        mock_token_manager.validate_offline_token = AsyncMock(return_value=True)

        # Act
        result = await keycloak_callback(
            code='test_code',
            state='test_state',
            request=mock_request,
            background_tasks=mock_background_tasks,
            user_authorizer=create_mock_user_authorizer(),
        )

    # Assert
    assert isinstance(result, RedirectResponse)
    assert result.headers['location'] == 'http://localhost:8000/install'


@pytest.mark.asyncio
async def test_keycloak_callback_direct_login_no_idp_skips_token_storage(
    mock_request, mock_background_tasks, create_keycloak_user_info
):
    """Direct username/password logins have identity_provider=None.

    Token storage and offline-token validation must be skipped, and the
    redirect should proceed normally.
    """
    mock_analytics = MagicMock()
    mock_org = MagicMock()
    mock_org.id = 'test_org_id'
    mock_org.name = 'Test Org'

    with (
        patch('server.routes.auth.token_manager') as mock_token_manager,
        patch('server.routes.auth.set_response_cookie') as mock_set_cookie,
        patch('server.routes.auth.UserStore') as mock_user_store,
        patch('server.routes.auth.get_analytics_service', return_value=mock_analytics),
        patch(
            'storage.org_store.OrgStore.get_org_by_id',
            new_callable=AsyncMock,
            return_value=mock_org,
        ),
        patch(
            'storage.org_store.OrgStore.get_orgs_by_ids',
            new_callable=AsyncMock,
            return_value=[mock_org],
        ),
        patch(
            'storage.org_member_store.OrgMemberStore.get_org_members_count',
            new_callable=AsyncMock,
            return_value=1,
        ),
    ):
        mock_user = MagicMock()
        mock_user.id = 'test_user_id'
        mock_user.current_org_id = 'test_org_id'
        mock_user.accepted_tos = '2025-01-01'
        mock_user.user_consents_to_analytics = True
        mock_user.org_members = []

        mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
        mock_user_store.create_user = AsyncMock(return_value=mock_user)
        mock_user_store.migrate_user = AsyncMock(return_value=mock_user)
        mock_user_store.backfill_contact_name = AsyncMock()
        mock_user_store.backfill_user_email = AsyncMock()
        mock_user_store.grant_super_admin_if_listed = AsyncMock()
        mock_user_store.record_login = AsyncMock()

        mock_token_manager.get_keycloak_tokens = AsyncMock(
            return_value=('test_access_token', 'test_refresh_token')
        )
        # Direct login: no identity_provider
        mock_token_manager.get_user_info = AsyncMock(
            return_value=create_keycloak_user_info(
                sub='test_user_id',
                preferred_username='test_user',
                identity_provider=None,
                email_verified=True,
            )
        )
        mock_token_manager.get_idp_token_by_user_id = AsyncMock(
            return_value='stored_access_token'
        )
        mock_token_manager.store_idp_tokens = AsyncMock()
        mock_token_manager.validate_offline_token = AsyncMock(return_value=True)

        result = await keycloak_callback(
            code='test_code',
            state='test_state',
            request=mock_request,
            background_tasks=mock_background_tasks,
            user_authorizer=create_mock_user_authorizer(),
        )

        assert isinstance(result, RedirectResponse)
        assert result.status_code == 302
        assert result.headers['location'] == 'test_state'

        # IdP token storage and offline-token validation must NOT run for direct logins
        mock_token_manager.store_idp_tokens.assert_not_called()
        mock_token_manager.validate_offline_token.assert_not_called()

        mock_set_cookie.assert_called_once_with(
            request=mock_request,
            response=result,
            keycloak_access_token='test_access_token',
            keycloak_refresh_token='test_refresh_token',
            secure=False,
            accepted_tos=True,
        )

        # Background analytics task still runs with idp=None
        mock_background_tasks.add_task.assert_called_once()
        background_fn = mock_background_tasks.add_task.call_args[0][0]
        background_kwargs = mock_background_tasks.add_task.call_args[1]
        await background_fn(**background_kwargs)
        assert background_kwargs['idp'] is None


@pytest.mark.asyncio
async def test_keycloak_callback_email_not_verified(
    mock_request, mock_background_tasks, create_keycloak_user_info
):
    """Test keycloak_callback when email is not verified."""
    # Arrange
    mock_verify_email = AsyncMock()
    mock_rate_limit = AsyncMock()
    with (
        patch('server.routes.auth.token_manager') as mock_token_manager,
        patch('server.routes.email.verify_email', mock_verify_email),
        patch('server.routes.auth.check_rate_limit_by_user_id', mock_rate_limit),
        patch('server.routes.auth.UserStore') as mock_user_store,
    ):
        mock_token_manager.get_keycloak_tokens = AsyncMock(
            return_value=('test_access_token', 'test_refresh_token')
        )
        mock_token_manager.get_user_info = AsyncMock(
            return_value=create_keycloak_user_info(
                sub='test_user_id',
                preferred_username='test_user',
                identity_provider='github',
                email_verified=False,
            )
        )
        mock_token_manager.get_idp_token_by_user_id = AsyncMock(
            return_value='stored_access_token'
        )
        mock_token_manager.store_idp_tokens = AsyncMock()

        # Mock the user creation
        mock_user = MagicMock()
        mock_user.id = 'test_user_id'
        mock_user.current_org_id = 'test_org_id'
        mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
        mock_user_store.create_user = AsyncMock(return_value=mock_user)
        mock_user_store.backfill_contact_name = AsyncMock()
        mock_user_store.backfill_user_email = AsyncMock()
        mock_user_store.grant_super_admin_if_listed = AsyncMock()
        mock_user_store.record_login = AsyncMock()

        # Act
        result = await keycloak_callback(
            code='test_code',
            state='test_state',
            request=mock_request,
            background_tasks=mock_background_tasks,
            user_authorizer=create_mock_user_authorizer(),
        )

        # Assert
        assert isinstance(result, RedirectResponse)
        assert result.status_code == 302
        assert 'email_verification_required=true' in result.headers['location']
        assert 'user_id=test_user_id' in result.headers['location']
        mock_verify_email.assert_called_once_with(
            request=mock_request, user_id='test_user_id', is_auth_flow=True
        )
        # Verify rate limit was checked
        mock_rate_limit.assert_called_once_with(
            request=mock_request,
            key_prefix='auth_verify_email',
            user_id='test_user_id',
            user_rate_limit_seconds=60,
            ip_rate_limit_seconds=120,
        )


@pytest.mark.asyncio
async def test_keycloak_callback_email_not_verified_missing_field(
    mock_request, mock_background_tasks, create_keycloak_user_info
):
    """Test keycloak_callback when email_verified field is missing (defaults to False)."""
    # Arrange
    mock_verify_email = AsyncMock()
    mock_rate_limit = AsyncMock()
    with (
        patch('server.routes.auth.token_manager') as mock_token_manager,
        patch('server.routes.email.verify_email', mock_verify_email),
        patch('server.routes.auth.check_rate_limit_by_user_id', mock_rate_limit),
        patch('server.routes.auth.UserStore') as mock_user_store,
    ):
        mock_token_manager.get_keycloak_tokens = AsyncMock(
            return_value=('test_access_token', 'test_refresh_token')
        )
        mock_token_manager.get_user_info = AsyncMock(
            return_value=create_keycloak_user_info(
                sub='test_user_id',
                preferred_username='test_user',
                identity_provider='github',
                # email_verified field is missing
            )
        )
        mock_token_manager.get_idp_token_by_user_id = AsyncMock(
            return_value='stored_access_token'
        )
        mock_token_manager.store_idp_tokens = AsyncMock()

        # Mock the user creation
        mock_user = MagicMock()
        mock_user.id = 'test_user_id'
        mock_user.current_org_id = 'test_org_id'
        mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
        mock_user_store.create_user = AsyncMock(return_value=mock_user)
        mock_user_store.backfill_contact_name = AsyncMock()
        mock_user_store.backfill_user_email = AsyncMock()
        mock_user_store.grant_super_admin_if_listed = AsyncMock()
        mock_user_store.record_login = AsyncMock()

        # Act
        result = await keycloak_callback(
            code='test_code',
            state='test_state',
            request=mock_request,
            background_tasks=mock_background_tasks,
            user_authorizer=create_mock_user_authorizer(),
        )

        # Assert
        assert isinstance(result, RedirectResponse)
        assert result.status_code == 302
        assert 'email_verification_required=true' in result.headers['location']
        assert 'user_id=test_user_id' in result.headers['location']
        mock_verify_email.assert_called_once_with(
            request=mock_request, user_id='test_user_id', is_auth_flow=True
        )


@pytest.mark.asyncio
async def test_keycloak_callback_email_verification_rate_limited(
    mock_request, mock_background_tasks, create_keycloak_user_info
):
    """Test keycloak_callback when email verification is rate limited.

    Users who repeatedly try to login without completing email verification
    should not trigger unlimited verification emails.
    """
    from fastapi import HTTPException

    # Arrange
    mock_verify_email = AsyncMock()
    mock_rate_limit = AsyncMock(
        side_effect=HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail='Too many requests. Please wait 1 minute before trying again.',
        )
    )
    with (
        patch('server.routes.auth.token_manager') as mock_token_manager,
        patch('server.routes.email.verify_email', mock_verify_email),
        patch('server.routes.auth.check_rate_limit_by_user_id', mock_rate_limit),
        patch('server.routes.auth.UserStore') as mock_user_store,
    ):
        mock_token_manager.get_keycloak_tokens = AsyncMock(
            return_value=('test_access_token', 'test_refresh_token')
        )
        mock_token_manager.get_user_info = AsyncMock(
            return_value=create_keycloak_user_info(
                sub='test_user_id',
                preferred_username='test_user',
                identity_provider='github',
                email_verified=False,
            )
        )
        mock_token_manager.get_idp_token_by_user_id = AsyncMock(
            return_value='stored_access_token'
        )
        mock_token_manager.store_idp_tokens = AsyncMock()

        # Mock the user creation
        mock_user = MagicMock()
        mock_user.id = 'test_user_id'
        mock_user.current_org_id = 'test_org_id'
        mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
        mock_user_store.create_user = AsyncMock(return_value=mock_user)
        mock_user_store.backfill_contact_name = AsyncMock()
        mock_user_store.backfill_user_email = AsyncMock()
        mock_user_store.grant_super_admin_if_listed = AsyncMock()
        mock_user_store.record_login = AsyncMock()

        # Act
        result = await keycloak_callback(
            code='test_code',
            state='test_state',
            request=mock_request,
            background_tasks=mock_background_tasks,
            user_authorizer=create_mock_user_authorizer(),
        )

        # Assert - should still redirect to verification page but NOT send email
        assert isinstance(result, RedirectResponse)
        assert result.status_code == 302
        assert 'email_verification_required=true' in result.headers['location']
        assert 'user_id=test_user_id' in result.headers['location']
        # When rate limited, the redirect URL should include rate_limited=true
        # so the frontend can show an appropriate message
        assert 'rate_limited=true' in result.headers['location']
        # verify_email should NOT have been called due to rate limit
        mock_verify_email.assert_not_called()
        mock_rate_limit.assert_called_once()


@pytest.mark.asyncio
async def test_keycloak_callback_success_without_offline_token(
    mock_request, mock_background_tasks, create_keycloak_user_info
):
    """Test successful keycloak_callback without valid offline token."""
    mock_analytics = MagicMock()
    mock_org = MagicMock()
    mock_org.id = 'test_org_id'
    mock_org.name = 'Test Org'

    with (
        patch('server.routes.auth.token_manager') as mock_token_manager,
        patch('server.routes.auth.set_response_cookie') as mock_set_cookie,
        patch(
            'server.routes.auth.KEYCLOAK_SERVER_URL_EXT', 'https://keycloak.example.com'
        ),
        patch('server.routes.auth.KEYCLOAK_REALM_NAME', 'test-realm'),
        patch('server.routes.auth.KEYCLOAK_CLIENT_ID', 'test-client'),
        patch('server.routes.auth.UserStore') as mock_user_store,
        patch('server.routes.auth.get_analytics_service', return_value=mock_analytics),
        patch(
            'storage.org_store.OrgStore.get_org_by_id',
            new_callable=AsyncMock,
            return_value=mock_org,
        ),
        patch(
            'storage.org_store.OrgStore.get_orgs_by_ids',
            new_callable=AsyncMock,
            return_value=[mock_org],
        ),
        patch(
            'storage.org_member_store.OrgMemberStore.get_org_members_count',
            new_callable=AsyncMock,
            return_value=1,
        ),
    ):
        # Mock user with accepted_tos and analytics consent
        mock_user = MagicMock()
        mock_user.id = 'test_user_id'
        mock_user.current_org_id = 'test_org_id'
        mock_user.accepted_tos = '2025-01-01'
        mock_user.user_consents_to_analytics = True
        mock_user.org_members = []

        # Setup UserStore mocks
        mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
        mock_user_store.create_user = AsyncMock(return_value=mock_user)
        mock_user_store.migrate_user = AsyncMock(return_value=mock_user)
        mock_user_store.backfill_contact_name = AsyncMock()
        mock_user_store.backfill_user_email = AsyncMock()
        mock_user_store.grant_super_admin_if_listed = AsyncMock()
        mock_user_store.record_login = AsyncMock()

        mock_token_manager.get_keycloak_tokens = AsyncMock(
            return_value=('test_access_token', 'test_refresh_token')
        )
        mock_token_manager.get_user_info = AsyncMock(
            return_value=create_keycloak_user_info(
                sub='test_user_id',
                preferred_username='test_user',
                identity_provider='github',
                email_verified=True,
            )
        )
        mock_token_manager.get_idp_token_by_user_id = AsyncMock(
            return_value='stored_access_token'
        )
        mock_token_manager.store_idp_tokens = AsyncMock()
        # Set validate_offline_token to return False to test the "without offline token" scenario
        mock_token_manager.validate_offline_token = AsyncMock(return_value=False)

        result = await keycloak_callback(
            code='test_code',
            state='test_state',
            request=mock_request,
            background_tasks=mock_background_tasks,
            user_authorizer=create_mock_user_authorizer(),
        )

        assert isinstance(result, RedirectResponse)
        assert result.status_code == 302
        # In this case, we should be redirected to the Keycloak offline token URL
        assert 'keycloak.example.com' in result.headers['location']
        assert 'offline_access' in result.headers['location']

        mock_token_manager.store_idp_tokens.assert_called_once_with(
            ProviderType.GITHUB, 'test_user_id', 'test_access_token'
        )
        # secure is based on web_url (http://localhost:8000/), not redirect_url
        # So secure=False because web_url starts with 'http://'
        mock_set_cookie.assert_called_once_with(
            request=mock_request,
            response=result,
            keycloak_access_token='test_access_token',
            keycloak_refresh_token='test_refresh_token',
            secure=False,
            accepted_tos=True,
        )

        # Verify background task was scheduled and execute it to test analytics
        mock_background_tasks.add_task.assert_called_once()
        background_fn = mock_background_tasks.add_task.call_args[0][0]
        background_kwargs = mock_background_tasks.add_task.call_args[1]

        # Execute the background function to verify analytics logic
        await background_fn(**background_kwargs)

        # Verify analytics service was called correctly
        mock_analytics.identify_user.assert_called_once()
        identify_kwargs = mock_analytics.identify_user.call_args.kwargs
        assert identify_kwargs['ctx'].user_id == 'test_user_id'
        assert identify_kwargs['ctx'].consented is True
        assert identify_kwargs['idp'] == 'github'

        mock_analytics.track_user_logged_in.assert_called_once()
        track_kwargs = mock_analytics.track_user_logged_in.call_args.kwargs
        assert track_kwargs['ctx'].user_id == 'test_user_id'
        assert track_kwargs['ctx'].org_id == 'test_org_id'
        assert track_kwargs['ctx'].consented is True
        assert track_kwargs['idp'] == 'github'


@pytest.mark.asyncio
async def test_keycloak_callback_redirects_to_keycloak_when_offline_token_invalid(
    mock_request, mock_background_tasks, create_keycloak_user_info
):
    """Test that keycloak_callback redirects to Keycloak when offline token is invalid.

    When a user doesn't have a valid offline token, they should be redirected
    to Keycloak to obtain one, rather than proceeding with invitation processing.
    """
    with (
        patch('server.routes.auth.token_manager') as mock_token_manager,
        patch('server.routes.auth.set_response_cookie') as mock_set_cookie,
        patch(
            'server.routes.auth.KEYCLOAK_SERVER_URL_EXT', 'https://keycloak.example.com'
        ),
        patch('server.routes.auth.KEYCLOAK_REALM_NAME', 'test-realm'),
        patch('server.routes.auth.KEYCLOAK_CLIENT_ID', 'test-client'),
        patch('server.routes.auth.UserStore') as mock_user_store,
        patch('server.routes.auth.get_analytics_service'),
        patch('storage.org_store.OrgStore.get_org_by_id', new_callable=AsyncMock),
        patch('server.routes.auth.OrgInvitationService') as mock_invitation_service,
    ):
        # Mock user with accepted_tos
        mock_user = MagicMock()
        mock_user.id = 'test_user_id'
        mock_user.current_org_id = 'test_org_id'
        mock_user.accepted_tos = '2025-01-01'

        mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
        mock_user_store.backfill_contact_name = AsyncMock()
        mock_user_store.backfill_user_email = AsyncMock()
        mock_user_store.grant_super_admin_if_listed = AsyncMock()
        mock_user_store.record_login = AsyncMock()

        mock_token_manager.get_keycloak_tokens = AsyncMock(
            return_value=('test_access_token', 'test_refresh_token')
        )
        mock_token_manager.get_user_info = AsyncMock(
            return_value=create_keycloak_user_info(
                sub='test_user_id',
                preferred_username='test_user',
                identity_provider='github',
                email_verified=True,
            )
        )
        mock_token_manager.get_idp_token_by_user_id = AsyncMock(
            return_value='stored_access_token'
        )
        mock_token_manager.store_idp_tokens = AsyncMock()
        mock_token_manager.validate_offline_token = AsyncMock(return_value=False)

        # Call with an invitation token to verify it's NOT processed
        import base64
        import json

        state_data = {
            'redirect_url': 'https://example.com/original-page',
            'invitation_token': 'inv-test-token-123',
        }
        encoded_state = base64.urlsafe_b64encode(
            json.dumps(state_data).encode()
        ).decode()

        result = await keycloak_callback(
            code='test_code',
            state=encoded_state,
            request=mock_request,
            background_tasks=mock_background_tasks,
            user_authorizer=create_mock_user_authorizer(),
        )

        # Should redirect to Keycloak for offline token
        assert isinstance(result, RedirectResponse)
        assert 'keycloak.example.com' in result.headers['location']
        assert 'offline_access' in result.headers['location']

        # Cookie should be set with accepted_tos=True (user has accepted TOS)
        mock_set_cookie.assert_called_once()
        assert mock_set_cookie.call_args[1]['accepted_tos'] is True

        # Invitation service should NOT be called (early return before invitation processing)
        mock_invitation_service.accept_invitation.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('invitation_token', ['fake-short', 'fake-invitation-token'])
async def test_keycloak_callback_keeps_invitation_tokens_out_of_logs(
    mock_request,
    mock_background_tasks,
    create_keycloak_user_info,
    caplog,
    invitation_token,
):
    user_id = uuid.uuid4()
    user = MagicMock(
        id=user_id, current_org_id=user_id, accepted_tos=None, org_members=[]
    )
    oauth_state = base64.urlsafe_b64encode(
        json.dumps(
            {
                'redirect_url': 'https://example.com/',
                'invitation_token': invitation_token,
            }
        ).encode()
    ).decode()
    with (
        caplog.at_level(logging.INFO),
        patch('server.routes.auth.token_manager', autospec=True) as token_manager,
        patch('server.routes.auth.UserStore', autospec=True) as user_store,
        patch('server.routes.auth.RECAPTCHA_SITE_KEY', None),
        patch('server.routes.auth.set_response_cookie'),
        patch('server.routes.auth.schedule_gitlab_repo_sync'),
        patch(
            'server.routes.auth.DefaultOrgBootstrapService.apply_for_user',
            return_value=user,
        ),
        patch(
            'server.routes.auth.OrgInvitationService.accept_pending_invitations_for_user',
            return_value=[],
        ),
        patch(
            'server.services.org_invitation_service.OrgInvitationStore.get_invitation_by_token',
            return_value=None,
        ) as lookup_invitation,
    ):
        token_manager.get_keycloak_tokens.return_value = (
            'access-token',
            'refresh-token',
        )
        token_manager.get_user_info.return_value = create_keycloak_user_info(
            sub=str(user_id), email_verified=True
        )
        user_store.get_user_by_id.return_value = user

        response = await keycloak_callback(
            code='test_code',
            state=oauth_state,
            request=mock_request,
            background_tasks=mock_background_tasks,
            user_authorizer=create_mock_user_authorizer(),
        )

    lookup_invitation.assert_awaited_once_with(invitation_token)
    assert response.status_code == status.HTTP_302_FOUND
    assert 'invitation_invalid' in response.headers['location']
    assert 'Processing invitation token during auth callback' in caplog.messages
    assert 'Accepting organization invitation' in caplog.messages
    assert invitation_token[:10] not in repr(
        [vars(record) for record in caplog.records]
    )


@pytest.mark.asyncio
async def test_keycloak_callback_account_linking_error(
    mock_request, mock_background_tasks
):
    """Test keycloak_callback with account linking error."""
    # Test the case where error is 'temporarily_unavailable' and error_description is 'authentication_expired'
    result = await keycloak_callback(
        code=None,
        state='http://redirect.example.com',
        error='temporarily_unavailable',
        error_description='authentication_expired',
        request=mock_request,
        background_tasks=mock_background_tasks,
        user_authorizer=create_mock_user_authorizer(),
    )

    assert isinstance(result, RedirectResponse)
    assert result.status_code == 302
    assert result.headers['location'] == 'http://redirect.example.com'


@pytest.mark.asyncio
async def test_keycloak_offline_callback_missing_code(mock_request):
    """Test keycloak_offline_callback with missing code."""
    result = await keycloak_offline_callback('', 'test_state', mock_request)

    assert isinstance(result, JSONResponse)
    assert result.status_code == status.HTTP_400_BAD_REQUEST
    assert 'error' in result.body.decode()
    assert 'Missing code' in result.body.decode()


@pytest.mark.asyncio
async def test_keycloak_offline_callback_token_retrieval_failure(mock_request):
    """Test keycloak_offline_callback when token retrieval fails."""
    with patch('server.routes.auth.token_manager') as mock_token_manager:
        mock_token_manager.get_keycloak_tokens = AsyncMock(return_value=(None, None))

        result = await keycloak_offline_callback(
            'test_code', 'test_state', mock_request
        )

        assert isinstance(result, JSONResponse)
        assert result.status_code == status.HTTP_400_BAD_REQUEST
        assert 'error' in result.body.decode()
        assert 'Problem retrieving Keycloak tokens' in result.body.decode()


@pytest.mark.asyncio
async def test_keycloak_offline_callback_missing_user_info(mock_request):
    """Test keycloak_offline_callback when user info is missing required fields."""
    from pydantic import ValidationError

    with patch('server.routes.auth.token_manager') as mock_token_manager:
        mock_token_manager.get_keycloak_tokens = AsyncMock(
            return_value=('test_access_token', 'test_refresh_token')
        )
        # With Pydantic model, missing 'sub' raises ValidationError during get_user_info
        mock_token_manager.get_user_info = AsyncMock(
            side_effect=ValidationError.from_exception_data(
                'KeycloakUserInfo',
                [
                    {
                        'type': 'missing',
                        'loc': ('sub',),
                        'input': {'some_field': 'value'},
                    }
                ],
            )
        )

        # The endpoint should propagate the error (or handle it gracefully)
        with pytest.raises(ValidationError):
            await keycloak_offline_callback('test_code', 'test_state', mock_request)


@pytest.mark.asyncio
async def test_keycloak_offline_callback_success(
    mock_request, mock_background_tasks, create_keycloak_user_info
):
    """Test successful keycloak_offline_callback."""
    with (
        patch('server.routes.auth.token_manager') as mock_token_manager,
        patch('server.routes.auth.UserStore') as mock_user_store,
        patch('server.routes.auth.set_response_cookie'),
        patch(
            'server.routes.auth._get_post_auth_redirect',
            new_callable=AsyncMock,
            return_value='test_state',
        ),
    ):
        # Mock user with accepted_tos
        mock_user = MagicMock()
        mock_user.accepted_tos = '2025-01-01'
        mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)

        mock_token_manager.get_keycloak_tokens = AsyncMock(
            return_value=('test_access_token', 'test_refresh_token')
        )
        mock_token_manager.get_user_info = AsyncMock(
            return_value=create_keycloak_user_info(sub='test_user_id')
        )
        mock_token_manager.get_idp_token_by_user_id = AsyncMock(
            return_value='stored_access_token'
        )
        mock_token_manager.store_idp_tokens = AsyncMock()
        mock_token_manager.store_offline_token = AsyncMock()

        result = await keycloak_offline_callback(
            'test_code', 'test_state', mock_request
        )

        assert isinstance(result, RedirectResponse)
        assert result.status_code == 302
        assert result.headers['location'] == 'test_state'

        mock_token_manager.store_offline_token.assert_called_once_with(
            user_id='test_user_id', offline_token='test_refresh_token'
        )


@pytest.mark.asyncio
async def test_authenticate_success():
    """Test successful authentication."""
    with patch('server.routes.auth.get_access_token') as mock_get_token:
        mock_get_token.return_value = 'test_access_token'

        result = await authenticate(MagicMock())

        assert isinstance(result, JSONResponse)
        assert result.status_code == status.HTTP_200_OK
        assert 'message' in result.body.decode()
        assert 'User authenticated' in result.body.decode()


@pytest.mark.asyncio
async def test_authenticate_failure():
    """Test authentication failure."""
    with patch('server.routes.auth.get_access_token') as mock_get_token:
        mock_get_token.side_effect = AuthError()

        # request.cookies is a real Mapping[str, str] in production; give the
        # mock a concrete dict so the cookie-clearing path (which now
        # reassembles chunked cookies) reads strings rather than MagicMocks.
        request = MagicMock()
        request.cookies = {'keycloak_auth': 'some-token'}
        result = await authenticate(request)

        assert isinstance(result, JSONResponse)
        assert result.status_code == status.HTTP_401_UNAUTHORIZED
        assert 'error' in result.body.decode()
        assert 'User is not authenticated' in result.body.decode()


@pytest.mark.asyncio
async def test_authenticate_transient_failure_preserves_cookie():
    with patch('server.routes.auth.get_access_token') as mock_get_token:
        mock_get_token.side_effect = TokenRefreshError(
            'Authentication service temporarily unavailable'
        )
        request = MagicMock()
        request.cookies = {'keycloak_auth': 'some-token'}

        result = await authenticate(request)

    assert isinstance(result, JSONResponse)
    assert result.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert 'Authentication service temporarily unavailable' in result.body.decode()
    assert 'set-cookie' not in result.headers


@pytest.mark.asyncio
async def test_logout_with_refresh_token():
    """Test logout with refresh token."""
    mock_request = MagicMock()
    mock_request.state.user_auth = SaasUserAuth(
        refresh_token=SecretStr('test-refresh-token'), user_id='test_user_id'
    )

    with patch('server.routes.auth.token_manager') as mock_token_manager:
        mock_token_manager.logout = AsyncMock()
        result = await logout(mock_request)

        assert isinstance(result, JSONResponse)
        assert result.status_code == status.HTTP_200_OK
        assert 'message' in result.body.decode()
        assert 'User logged out' in result.body.decode()

        mock_token_manager.logout.assert_called_once_with('test-refresh-token')
        # Cookie should be deleted
        assert 'set-cookie' in result.headers


@pytest.mark.asyncio
async def test_logout_without_refresh_token():
    """Test logout without refresh token."""
    mock_request = MagicMock(state=MagicMock(user_auth=None))
    # No refresh_token attribute

    with patch('server.routes.auth.token_manager') as mock_token_manager:
        with patch(
            'openhands.app_server.user_auth.default_user_auth.DefaultUserAuth.get_instance'
        ) as mock_get_instance:
            mock_get_instance.side_effect = AuthError()
            result = await logout(mock_request)

            assert isinstance(result, JSONResponse)
            assert result.status_code == status.HTTP_200_OK
            assert 'message' in result.body.decode()
            assert 'User logged out' in result.body.decode()

            mock_token_manager.logout.assert_not_called()
            assert 'set-cookie' in result.headers


@pytest.mark.asyncio
async def test_logout_with_bearer_auth_does_not_revoke_offline_token():
    """``/api/logout`` must not revoke the offline_token for bearer auth.

    A logout call that resolves to a *bearer* auth user (e.g., the
    browser also carried an ``Authorization: Bearer <api-key>`` header)
    must NOT invoke Keycloak's logout — that would revoke the user's
    offline session and break every API key minted for them. The cookie
    itself must still be deleted.
    """
    mock_request = MagicMock()
    mock_request.state.user_auth = SaasUserAuth(
        refresh_token=SecretStr('the-users-offline-token'),
        user_id='test_user_id',
        auth_type=AuthType.BEARER,
    )

    with patch('server.routes.auth.token_manager') as mock_token_manager:
        mock_token_manager.logout = AsyncMock()
        result = await logout(mock_request)

        assert isinstance(result, JSONResponse)
        assert result.status_code == status.HTTP_200_OK
        assert 'User logged out' in result.body.decode()

        # The offline token must NOT be revoked by a browser logout click.
        mock_token_manager.logout.assert_not_called()
        # The cookie itself is always removed.
        assert 'set-cookie' in result.headers


@pytest.mark.asyncio
async def test_logout_with_cookie_auth_terminates_keycloak_session():
    """Cookie-auth logout still terminates the Keycloak session.

    The bearer-auth guard added to ``/api/logout`` must not regress this
    common case.
    """
    mock_request = MagicMock()
    mock_request.state.user_auth = SaasUserAuth(
        refresh_token=SecretStr('cookie-refresh-token'),
        user_id='test_user_id',
        auth_type=AuthType.COOKIE,
    )

    with patch('server.routes.auth.token_manager') as mock_token_manager:
        mock_token_manager.logout = AsyncMock()
        result = await logout(mock_request)

        assert isinstance(result, JSONResponse)
        assert result.status_code == status.HTTP_200_OK
        mock_token_manager.logout.assert_awaited_once_with('cookie-refresh-token')
        assert 'set-cookie' in result.headers


@pytest.mark.asyncio
async def test_keycloak_callback_blocked_email_domain(
    mock_request, mock_background_tasks, create_keycloak_user_info
):
    """Test keycloak_callback when user authorization fails (blocked email domain)."""
    # Arrange
    with (
        patch('server.routes.auth.token_manager') as mock_token_manager,
        patch('server.routes.auth.UserStore') as mock_user_store,
    ):
        mock_token_manager.get_keycloak_tokens = AsyncMock(
            return_value=('test_access_token', 'test_refresh_token')
        )
        mock_token_manager.get_user_info = AsyncMock(
            return_value=create_keycloak_user_info(
                sub='test_user_id',
                preferred_username='test_user',
                email='user@colsch.us',
                identity_provider='github',
            )
        )

        # Mock the user creation
        mock_user = MagicMock()
        mock_user.id = 'test_user_id'
        mock_user.current_org_id = 'test_org_id'
        mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
        mock_user_store.create_user = AsyncMock(return_value=mock_user)
        mock_user_store.backfill_contact_name = AsyncMock()
        mock_user_store.backfill_user_email = AsyncMock()
        mock_user_store.grant_super_admin_if_listed = AsyncMock()
        mock_user_store.record_login = AsyncMock()

        # Create mock user authorizer that blocks the user
        mock_authorizer = create_mock_user_authorizer(
            success=False, error_detail='blocked'
        )

        # Act
        with pytest.raises(HTTPException) as exc_info:
            await keycloak_callback(
                code='test_code',
                state='test_state',
                request=mock_request,
                background_tasks=mock_background_tasks,
                user_authorizer=mock_authorizer,
            )

        # Assert
        assert exc_info.value.status_code == status.HTTP_401_UNAUTHORIZED
        assert exc_info.value.detail == 'blocked'


@pytest.mark.asyncio
async def test_keycloak_callback_missing_email(
    mock_request, mock_background_tasks, create_keycloak_user_info
):
    """Test keycloak_callback when user info does not contain email."""
    # Arrange
    with (
        patch('server.routes.auth.token_manager') as mock_token_manager,
        patch(
            'storage.user_authorization_store.UserAuthorizationStore'
        ) as mock_user_auth_store,
        patch('server.routes.auth.a_session_maker') as mock_session_maker,
        patch('server.routes.auth.UserStore') as mock_user_store,
    ):
        mock_session = MagicMock()
        mock_session_maker.return_value.__enter__.return_value = mock_session
        mock_query = MagicMock()
        mock_session.query.return_value = mock_query
        mock_query.filter.return_value = mock_query

        mock_user_settings = MagicMock()
        mock_user_settings.accepted_tos = '2025-01-01'
        mock_query.first.return_value = mock_user_settings

        mock_token_manager.get_keycloak_tokens = AsyncMock(
            return_value=('test_access_token', 'test_refresh_token')
        )
        mock_token_manager.get_user_info = AsyncMock(
            return_value=create_keycloak_user_info(
                sub='test_user_id',
                preferred_username='test_user',
                identity_provider='github',
                email_verified=True,
                # No email field
            )
        )
        mock_token_manager.get_idp_token_by_user_id = AsyncMock(
            return_value='stored_access_token'
        )
        mock_token_manager.store_idp_tokens = AsyncMock()
        mock_token_manager.validate_offline_token = AsyncMock(return_value=True)

        # Mock the user creation
        mock_user = MagicMock()
        mock_user.id = 'test_user_id'
        mock_user.current_org_id = 'test_org_id'
        mock_user.accepted_tos = '2025-01-01'
        mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
        mock_user_store.create_user = AsyncMock(return_value=mock_user)
        mock_user_store.backfill_contact_name = AsyncMock()
        mock_user_store.backfill_user_email = AsyncMock()
        mock_user_store.grant_super_admin_if_listed = AsyncMock()
        mock_user_store.record_login = AsyncMock()

        # Act
        result = await keycloak_callback(
            code='test_code',
            state='test_state',
            request=mock_request,
            background_tasks=mock_background_tasks,
            user_authorizer=create_mock_user_authorizer(),
        )

        # Assert
        assert isinstance(result, RedirectResponse)
        mock_user_auth_store.get_authorization_type.assert_not_called()
        mock_token_manager.disable_keycloak_user.assert_not_called()


@pytest.mark.asyncio
async def test_keycloak_callback_duplicate_email_detected(
    mock_request, mock_background_tasks, create_keycloak_user_info
):
    """Test keycloak_callback when duplicate email is detected by UserAuthorizer.

    Note: Duplicate email detection has been moved to DefaultUserAuthorizer.
    This test verifies that keycloak_callback correctly handles the authorization
    failure when a duplicate email is detected.
    """
    with (
        patch('server.routes.auth.token_manager') as mock_token_manager,
        patch('server.routes.auth.UserStore') as mock_user_store,
    ):
        # Arrange
        mock_token_manager.get_keycloak_tokens = AsyncMock(
            return_value=('test_access_token', 'test_refresh_token')
        )
        mock_token_manager.get_user_info = AsyncMock(
            return_value=create_keycloak_user_info(
                sub='test_user_id',
                preferred_username='test_user',
                email='joe+test@example.com',
                identity_provider='github',
            )
        )

        # Mock the user creation
        mock_user = MagicMock()
        mock_user.id = 'test_user_id'
        mock_user.current_org_id = 'test_org_id'
        mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
        mock_user_store.create_user = AsyncMock(return_value=mock_user)
        mock_user_store.backfill_contact_name = AsyncMock()
        mock_user_store.backfill_user_email = AsyncMock()
        mock_user_store.grant_super_admin_if_listed = AsyncMock()
        mock_user_store.record_login = AsyncMock()

        # Create mock authorizer that returns duplicate_email error
        mock_authorizer = create_mock_user_authorizer(
            success=False, error_detail='duplicate_email'
        )

        # Act & Assert - should raise HTTPException with 401
        with pytest.raises(HTTPException) as exc_info:
            await keycloak_callback(
                code='test_code',
                state='test_state',
                request=mock_request,
                background_tasks=mock_background_tasks,
                user_authorizer=mock_authorizer,
            )

        assert exc_info.value.status_code == status.HTTP_401_UNAUTHORIZED
        assert exc_info.value.detail == 'duplicate_email'


@pytest.mark.asyncio
async def test_keycloak_callback_duplicate_email_deletes_new_keycloak_user(
    mock_request, mock_background_tasks, create_keycloak_user_info
):
    """Test that new Keycloak user is deleted when duplicate email is detected.

    When a user attempts to sign up with a +modifier email (e.g., joe+1@example.com)
    and an account with the base email already exists, the newly created Keycloak
    user should be deleted to prevent orphaned accounts from blocking future sign-ins.
    """
    with (
        patch('server.routes.auth.token_manager') as mock_token_manager,
        patch('server.routes.auth.UserStore') as mock_user_store,
    ):
        # Arrange
        mock_token_manager.get_keycloak_tokens = AsyncMock(
            return_value=('test_access_token', 'test_refresh_token')
        )
        mock_token_manager.get_user_info = AsyncMock(
            return_value=create_keycloak_user_info(
                sub='new_user_id',
                preferred_username='test_user',
                email='joe+1@example.com',
                identity_provider='github',
            )
        )
        mock_token_manager.delete_keycloak_user = AsyncMock(return_value=True)

        # User does NOT exist in UserStore (new signup attempt)
        mock_user_store.get_user_by_id = AsyncMock(return_value=None)

        # Create mock authorizer that returns duplicate_email error
        mock_authorizer = create_mock_user_authorizer(
            success=False, error_detail='duplicate_email'
        )

        # Act & Assert
        with pytest.raises(HTTPException) as exc_info:
            await keycloak_callback(
                code='test_code',
                state='test_state',
                request=mock_request,
                background_tasks=mock_background_tasks,
                user_authorizer=mock_authorizer,
            )

        assert exc_info.value.status_code == status.HTTP_401_UNAUTHORIZED
        assert exc_info.value.detail == 'duplicate_email'
        # Keycloak user should be deleted since user doesn't exist in UserStore
        mock_token_manager.delete_keycloak_user.assert_called_once_with('new_user_id')


@pytest.mark.asyncio
async def test_keycloak_callback_duplicate_email_preserves_existing_user(
    mock_request, mock_background_tasks, create_keycloak_user_info
):
    """Test that existing users are not deleted when duplicate email is detected.

    When an existing user signs in and duplicate email is detected (e.g., because
    another account with the same base email was created while duplicate checking
    was disabled), the existing user's Keycloak account should NOT be deleted.
    """
    with (
        patch('server.routes.auth.token_manager') as mock_token_manager,
        patch('server.routes.auth.UserStore') as mock_user_store,
    ):
        # Arrange
        mock_token_manager.get_keycloak_tokens = AsyncMock(
            return_value=('test_access_token', 'test_refresh_token')
        )
        mock_token_manager.get_user_info = AsyncMock(
            return_value=create_keycloak_user_info(
                sub='existing_user_id',
                preferred_username='test_user',
                email='joe@example.com',
                identity_provider='github',
            )
        )
        mock_token_manager.delete_keycloak_user = AsyncMock(return_value=True)

        # User EXISTS in UserStore (legitimate existing user)
        mock_existing_user = MagicMock()
        mock_existing_user.id = 'existing_user_id'
        mock_user_store.get_user_by_id = AsyncMock(return_value=mock_existing_user)

        # Create mock authorizer that returns duplicate_email error
        mock_authorizer = create_mock_user_authorizer(
            success=False, error_detail='duplicate_email'
        )

        # Act & Assert
        with pytest.raises(HTTPException) as exc_info:
            await keycloak_callback(
                code='test_code',
                state='test_state',
                request=mock_request,
                background_tasks=mock_background_tasks,
                user_authorizer=mock_authorizer,
            )

        assert exc_info.value.status_code == status.HTTP_401_UNAUTHORIZED
        assert exc_info.value.detail == 'duplicate_email'
        # Keycloak user should NOT be deleted since user exists in UserStore
        mock_token_manager.delete_keycloak_user.assert_not_called()


@pytest.mark.asyncio
async def test_keycloak_callback_duplicate_check_exception(
    mock_request, mock_background_tasks, create_keycloak_user_info
):
    """Test keycloak_callback when duplicate check raises exception."""
    with (
        patch('server.routes.auth.token_manager') as mock_token_manager,
        patch('server.routes.auth.a_session_maker') as mock_session_maker,
        patch('server.routes.auth.UserStore') as mock_user_store,
    ):
        # Arrange
        mock_session = MagicMock()
        mock_session_maker.return_value.__enter__.return_value = mock_session
        mock_query = MagicMock()
        mock_session.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_user_settings = MagicMock()
        mock_user_settings.accepted_tos = '2025-01-01'
        mock_query.first.return_value = mock_user_settings

        mock_token_manager.get_keycloak_tokens = AsyncMock(
            return_value=('test_access_token', 'test_refresh_token')
        )
        mock_token_manager.get_user_info = AsyncMock(
            return_value=create_keycloak_user_info(
                sub='test_user_id',
                preferred_username='test_user',
                email='joe+test@example.com',
                identity_provider='github',
                email_verified=True,
            )
        )
        mock_token_manager.check_duplicate_base_email = AsyncMock(
            side_effect=Exception('Check failed')
        )
        mock_token_manager.get_idp_token_by_user_id = AsyncMock(
            return_value='stored_access_token'
        )
        mock_token_manager.store_idp_tokens = AsyncMock()
        mock_token_manager.validate_offline_token = AsyncMock(return_value=True)

        # Mock the user creation
        mock_user = MagicMock()
        mock_user.id = 'test_user_id'
        mock_user.current_org_id = 'test_org_id'
        mock_user.accepted_tos = '2025-01-01'
        mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
        mock_user_store.create_user = AsyncMock(return_value=mock_user)
        mock_user_store.backfill_contact_name = AsyncMock()
        mock_user_store.backfill_user_email = AsyncMock()
        mock_user_store.grant_super_admin_if_listed = AsyncMock()
        mock_user_store.record_login = AsyncMock()

        # Act
        result = await keycloak_callback(
            code='test_code',
            state='test_state',
            request=mock_request,
            background_tasks=mock_background_tasks,
            user_authorizer=create_mock_user_authorizer(),
        )

        # Assert
        # Should proceed with normal flow despite exception (fail open)
        assert isinstance(result, RedirectResponse)
        assert result.status_code == 302


@pytest.mark.asyncio
async def test_keycloak_callback_no_duplicate_email(
    mock_request, mock_background_tasks, create_keycloak_user_info
):
    """Test keycloak_callback when authorization succeeds (no duplicate email).

    Note: Duplicate email detection has been moved to DefaultUserAuthorizer.
    This test verifies the normal flow when authorization is successful.
    """
    with (
        patch('server.routes.auth.token_manager') as mock_token_manager,
        patch('server.routes.auth.a_session_maker') as mock_session_maker,
        patch('server.routes.auth.UserStore') as mock_user_store,
    ):
        # Arrange
        mock_session = MagicMock()
        mock_session_maker.return_value.__enter__.return_value = mock_session
        mock_query = MagicMock()
        mock_session.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_user_settings = MagicMock()
        mock_user_settings.accepted_tos = '2025-01-01'
        mock_query.first.return_value = mock_user_settings

        mock_token_manager.get_keycloak_tokens = AsyncMock(
            return_value=('test_access_token', 'test_refresh_token')
        )
        mock_token_manager.get_user_info = AsyncMock(
            return_value=create_keycloak_user_info(
                sub='test_user_id',
                preferred_username='test_user',
                email='joe+test@example.com',
                identity_provider='github',
                email_verified=True,
            )
        )
        mock_token_manager.get_idp_token_by_user_id = AsyncMock(
            return_value='stored_access_token'
        )
        mock_token_manager.store_idp_tokens = AsyncMock()
        mock_token_manager.validate_offline_token = AsyncMock(return_value=True)

        # Mock the user creation
        mock_user = MagicMock()
        mock_user.id = 'test_user_id'
        mock_user.current_org_id = 'test_org_id'
        mock_user.accepted_tos = '2025-01-01'
        mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
        mock_user_store.create_user = AsyncMock(return_value=mock_user)
        mock_user_store.backfill_contact_name = AsyncMock()
        mock_user_store.backfill_user_email = AsyncMock()
        mock_user_store.grant_super_admin_if_listed = AsyncMock()
        mock_user_store.record_login = AsyncMock()

        # Act - use successful authorizer (no duplicate detected)
        result = await keycloak_callback(
            code='test_code',
            state='test_state',
            request=mock_request,
            background_tasks=mock_background_tasks,
            user_authorizer=create_mock_user_authorizer(success=True),
        )

        # Assert - normal redirect flow should succeed
        assert isinstance(result, RedirectResponse)
        assert result.status_code == 302


@pytest.mark.asyncio
async def test_keycloak_callback_no_email_in_user_info(
    mock_request, mock_background_tasks, create_keycloak_user_info
):
    """Test keycloak_callback when email is not in user_info."""
    with (
        patch('server.routes.auth.token_manager') as mock_token_manager,
        patch('server.routes.auth.a_session_maker') as mock_session_maker,
        patch('server.routes.auth.UserStore') as mock_user_store,
    ):
        # Arrange
        mock_session = MagicMock()
        mock_session_maker.return_value.__enter__.return_value = mock_session
        mock_query = MagicMock()
        mock_session.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_user_settings = MagicMock()
        mock_user_settings.accepted_tos = '2025-01-01'
        mock_query.first.return_value = mock_user_settings

        mock_token_manager.get_keycloak_tokens = AsyncMock(
            return_value=('test_access_token', 'test_refresh_token')
        )
        mock_token_manager.get_user_info = AsyncMock(
            return_value=create_keycloak_user_info(
                sub='test_user_id',
                preferred_username='test_user',
                # No email field
                identity_provider='github',
                email_verified=True,
            )
        )
        mock_token_manager.get_idp_token_by_user_id = AsyncMock(
            return_value='stored_access_token'
        )
        mock_token_manager.store_idp_tokens = AsyncMock()
        mock_token_manager.validate_offline_token = AsyncMock(return_value=True)

        # Mock the user creation
        mock_user = MagicMock()
        mock_user.id = 'test_user_id'
        mock_user.current_org_id = 'test_org_id'
        mock_user.accepted_tos = '2025-01-01'
        mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
        mock_user_store.create_user = AsyncMock(return_value=mock_user)
        mock_user_store.backfill_contact_name = AsyncMock()
        mock_user_store.backfill_user_email = AsyncMock()
        mock_user_store.grant_super_admin_if_listed = AsyncMock()
        mock_user_store.record_login = AsyncMock()

        # Act
        result = await keycloak_callback(
            code='test_code',
            state='test_state',
            request=mock_request,
            background_tasks=mock_background_tasks,
            user_authorizer=create_mock_user_authorizer(),
        )

        # Assert
        assert isinstance(result, RedirectResponse)
        assert result.status_code == 302
        # Should not check for duplicate when email is missing
        mock_token_manager.check_duplicate_base_email.assert_not_called()


class TestKeycloakCallbackRecaptcha:
    """Tests for reCAPTCHA integration in keycloak_callback()."""

    @pytest.mark.asyncio
    async def test_login_allows_when_recaptcha_score_is_high(
        self, mock_request, mock_background_tasks, create_keycloak_user_info
    ):
        """Test that login proceeds when reCAPTCHA score is high."""
        # Arrange
        state_data = {
            'redirect_url': 'https://example.com',
            'recaptcha_token': 'test-token',
        }
        encoded_state = base64.urlsafe_b64encode(
            json.dumps(state_data).encode()
        ).decode()

        mock_assessment_result = MagicMock()
        mock_assessment_result.allowed = True
        mock_assessment_result.score = 0.9

        with (
            patch('server.routes.auth.token_manager') as mock_token_manager,
            patch('server.routes.auth.recaptcha_service') as mock_recaptcha_service,
            patch('server.routes.auth.RECAPTCHA_SITE_KEY', 'test-site-key'),
            patch('server.routes.auth.a_session_maker') as mock_session_maker,
            patch(
                'storage.user_authorization_store.UserAuthorizationStore'
            ) as mock_user_auth_store,
            patch('server.routes.auth.set_response_cookie'),
            patch('server.routes.auth.get_analytics_service'),
            patch('storage.org_store.OrgStore.get_org_by_id', new_callable=AsyncMock),
            patch('server.routes.email.verify_email', new_callable=AsyncMock),
            patch('server.routes.auth.UserStore') as mock_user_store,
        ):
            mock_session = MagicMock()
            mock_session_maker.return_value.__enter__.return_value = mock_session
            mock_query = MagicMock()
            mock_session.query.return_value = mock_query
            mock_query.filter.return_value = mock_query
            mock_user_settings = MagicMock()
            mock_user_settings.accepted_tos = '2025-01-01'
            mock_query.first.return_value = mock_user_settings

            mock_token_manager.get_keycloak_tokens = AsyncMock(
                return_value=('test_access_token', 'test_refresh_token')
            )
            mock_token_manager.get_user_info = AsyncMock(
                return_value=create_keycloak_user_info(
                    sub='test_user_id',
                    preferred_username='test_user',
                    email='user@example.com',
                    identity_provider='github',
                    email_verified=True,
                )
            )
            mock_token_manager.get_idp_token_by_user_id = AsyncMock(
                return_value='stored_access_token'
            )
            mock_token_manager.store_idp_tokens = AsyncMock()
            mock_token_manager.validate_offline_token = AsyncMock(return_value=True)
            mock_token_manager.check_duplicate_base_email = AsyncMock(
                return_value=False
            )

            # Setup UserStore mocks
            mock_user = MagicMock()
            mock_user.id = 'test_user_id'
            mock_user.current_org_id = 'test_org_id'
            mock_user.accepted_tos = '2025-01-01'
            mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
            mock_user_store.create_user = AsyncMock(return_value=mock_user)
            mock_user_store.backfill_contact_name = AsyncMock()
            mock_user_store.backfill_user_email = AsyncMock()
            mock_user_store.grant_super_admin_if_listed = AsyncMock()
            mock_user_store.record_login = AsyncMock()

            mock_user_auth_store.get_authorization_type = AsyncMock(return_value=None)

            # Patch the module-level recaptcha_service instance
            mock_recaptcha_service.create_assessment.return_value = (
                mock_assessment_result
            )

            # Act
            result = await keycloak_callback(
                code='test_code',
                state=encoded_state,
                request=mock_request,
                background_tasks=mock_background_tasks,
                user_authorizer=create_mock_user_authorizer(),
            )

            # Assert
            assert isinstance(result, RedirectResponse)
            assert result.status_code == 302
            mock_recaptcha_service.create_assessment.assert_called_once()

    @pytest.mark.asyncio
    async def test_login_blocks_when_recaptcha_score_is_low(
        self, mock_request, mock_background_tasks, create_keycloak_user_info
    ):
        """Test that login is blocked and redirected when reCAPTCHA score is low."""
        # Arrange
        state_data = {
            'redirect_url': 'https://example.com',
            'recaptcha_token': 'test-token',
        }
        encoded_state = base64.urlsafe_b64encode(
            json.dumps(state_data).encode()
        ).decode()

        mock_assessment_result = MagicMock()
        mock_assessment_result.allowed = False
        mock_assessment_result.score = 0.2

        with (
            patch('server.routes.auth.token_manager') as mock_token_manager,
            patch('server.routes.auth.recaptcha_service') as mock_recaptcha_service,
            patch('server.routes.auth.RECAPTCHA_SITE_KEY', 'test-site-key'),
            patch(
                'storage.user_authorization_store.UserAuthorizationStore'
            ) as mock_user_auth_store,
            patch('server.routes.auth.UserStore') as mock_user_store,
        ):
            mock_token_manager.get_keycloak_tokens = AsyncMock(
                return_value=('test_access_token', 'test_refresh_token')
            )
            mock_token_manager.get_user_info = AsyncMock(
                return_value=create_keycloak_user_info(
                    sub='test_user_id',
                    preferred_username='test_user',
                    email='user@example.com',
                )
            )
            mock_token_manager.check_duplicate_base_email = AsyncMock(
                return_value=False
            )

            # Setup UserStore mocks
            mock_user = MagicMock()
            mock_user.id = 'test_user_id'
            mock_user.current_org_id = 'test_org_id'
            mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
            mock_user_store.create_user = AsyncMock(return_value=mock_user)
            mock_user_store.backfill_contact_name = AsyncMock()
            mock_user_store.backfill_user_email = AsyncMock()
            mock_user_store.grant_super_admin_if_listed = AsyncMock()
            mock_user_store.record_login = AsyncMock()

            mock_user_auth_store.get_authorization_type = AsyncMock(return_value=None)

            # Patch the module-level recaptcha_service instance
            mock_recaptcha_service.create_assessment.return_value = (
                mock_assessment_result
            )

            # Act
            result = await keycloak_callback(
                code='test_code',
                state=encoded_state,
                request=mock_request,
                background_tasks=mock_background_tasks,
                user_authorizer=create_mock_user_authorizer(),
            )

            # Assert
            assert isinstance(result, RedirectResponse)
            assert result.status_code == 302
            assert 'recaptcha_blocked=true' in result.headers['location']

    @pytest.mark.asyncio
    async def test_login_ignores_x_forwarded_for(
        self, mock_request, mock_background_tasks, create_keycloak_user_info
    ):
        """Test that X-Forwarded-For does not change the IP sent to reCAPTCHA."""
        # Arrange
        state_data = {
            'redirect_url': 'https://example.com',
            'recaptcha_token': 'test-token',
        }
        encoded_state = base64.urlsafe_b64encode(
            json.dumps(state_data).encode()
        ).decode()

        mock_request.headers = {'X-Forwarded-For': '203.0.113.99'}
        mock_request.client = MagicMock()
        mock_request.client.host = '198.51.100.9'

        mock_assessment_result = MagicMock()
        mock_assessment_result.allowed = True

        with (
            patch('server.routes.auth.token_manager') as mock_token_manager,
            patch('server.routes.auth.recaptcha_service') as mock_recaptcha_service,
            patch('server.routes.auth.RECAPTCHA_SITE_KEY', 'test-site-key'),
            patch(
                'storage.user_authorization_store.UserAuthorizationStore'
            ) as mock_user_auth_store,
            patch('server.routes.auth.a_session_maker') as mock_session_maker,
            patch('server.routes.auth.set_response_cookie'),
            patch('server.routes.auth.get_analytics_service'),
            patch('storage.org_store.OrgStore.get_org_by_id', new_callable=AsyncMock),
            patch('server.routes.email.verify_email', new_callable=AsyncMock),
            patch('server.routes.auth.UserStore') as mock_user_store,
        ):
            mock_session = MagicMock()
            mock_session_maker.return_value.__enter__.return_value = mock_session
            mock_query = MagicMock()
            mock_session.query.return_value = mock_query
            mock_query.filter.return_value = mock_query
            mock_user_settings = MagicMock()
            mock_user_settings.accepted_tos = '2025-01-01'
            mock_query.first.return_value = mock_user_settings

            mock_token_manager.get_keycloak_tokens = AsyncMock(
                return_value=('test_access_token', 'test_refresh_token')
            )
            mock_token_manager.get_user_info = AsyncMock(
                return_value=create_keycloak_user_info(
                    sub='test_user_id',
                    preferred_username='test_user',
                    email='user@example.com',
                    identity_provider='github',
                    email_verified=True,
                )
            )
            mock_token_manager.get_idp_token_by_user_id = AsyncMock(
                return_value='stored_access_token'
            )
            mock_token_manager.store_idp_tokens = AsyncMock()
            mock_token_manager.validate_offline_token = AsyncMock(return_value=True)
            mock_token_manager.check_duplicate_base_email = AsyncMock(
                return_value=False
            )

            # Setup UserStore mocks
            mock_user = MagicMock()
            mock_user.id = 'test_user_id'
            mock_user.current_org_id = 'test_org_id'
            mock_user.accepted_tos = '2025-01-01'
            mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
            mock_user_store.create_user = AsyncMock(return_value=mock_user)
            mock_user_store.backfill_contact_name = AsyncMock()
            mock_user_store.backfill_user_email = AsyncMock()
            mock_user_store.grant_super_admin_if_listed = AsyncMock()
            mock_user_store.record_login = AsyncMock()

            mock_user_auth_store.get_authorization_type = AsyncMock(return_value=None)

            # Patch the module-level recaptcha_service instance
            mock_recaptcha_service.create_assessment.return_value = (
                mock_assessment_result
            )

            # Act
            await keycloak_callback(
                code='test_code',
                state=encoded_state,
                request=mock_request,
                background_tasks=mock_background_tasks,
                user_authorizer=create_mock_user_authorizer(),
            )

            # Assert
            call_args = mock_recaptcha_service.create_assessment.call_args
            assert call_args[1]['user_ip'] == '198.51.100.9'

    @pytest.mark.asyncio
    async def test_login_uses_client_host_when_x_forwarded_for_missing(
        self, mock_request, mock_background_tasks, create_keycloak_user_info
    ):
        """Test that client.host is used when X-Forwarded-For is missing."""
        # Arrange
        state_data = {
            'redirect_url': 'https://example.com',
            'recaptcha_token': 'test-token',
        }
        encoded_state = base64.urlsafe_b64encode(
            json.dumps(state_data).encode()
        ).decode()

        mock_request.headers = {}
        mock_request.client = MagicMock()
        mock_request.client.host = '192.168.1.2'

        mock_assessment_result = MagicMock()
        mock_assessment_result.allowed = True

        with (
            patch('server.routes.auth.token_manager') as mock_token_manager,
            patch('server.routes.auth.recaptcha_service') as mock_recaptcha_service,
            patch('server.routes.auth.RECAPTCHA_SITE_KEY', 'test-site-key'),
            patch(
                'storage.user_authorization_store.UserAuthorizationStore'
            ) as mock_user_auth_store,
            patch('server.routes.auth.a_session_maker') as mock_session_maker,
            patch('server.routes.auth.set_response_cookie'),
            patch('server.routes.auth.get_analytics_service'),
            patch('storage.org_store.OrgStore.get_org_by_id', new_callable=AsyncMock),
            patch('server.routes.email.verify_email', new_callable=AsyncMock),
            patch('server.routes.auth.UserStore') as mock_user_store,
        ):
            mock_session = MagicMock()
            mock_session_maker.return_value.__enter__.return_value = mock_session
            mock_query = MagicMock()
            mock_session.query.return_value = mock_query
            mock_query.filter.return_value = mock_query
            mock_user_settings = MagicMock()
            mock_user_settings.accepted_tos = '2025-01-01'
            mock_query.first.return_value = mock_user_settings

            mock_token_manager.get_keycloak_tokens = AsyncMock(
                return_value=('test_access_token', 'test_refresh_token')
            )
            mock_token_manager.get_user_info = AsyncMock(
                return_value=create_keycloak_user_info(
                    sub='test_user_id',
                    preferred_username='test_user',
                    email='user@example.com',
                    identity_provider='github',
                    email_verified=True,
                )
            )
            mock_token_manager.get_idp_token_by_user_id = AsyncMock(
                return_value='stored_access_token'
            )
            mock_token_manager.store_idp_tokens = AsyncMock()
            mock_token_manager.validate_offline_token = AsyncMock(return_value=True)
            mock_token_manager.check_duplicate_base_email = AsyncMock(
                return_value=False
            )

            # Setup UserStore mocks
            mock_user = MagicMock()
            mock_user.id = 'test_user_id'
            mock_user.current_org_id = 'test_org_id'
            mock_user.accepted_tos = '2025-01-01'
            mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
            mock_user_store.create_user = AsyncMock(return_value=mock_user)
            mock_user_store.backfill_contact_name = AsyncMock()
            mock_user_store.backfill_user_email = AsyncMock()
            mock_user_store.grant_super_admin_if_listed = AsyncMock()
            mock_user_store.record_login = AsyncMock()

            mock_user_auth_store.get_authorization_type = AsyncMock(return_value=None)

            # Patch the module-level recaptcha_service instance
            mock_recaptcha_service.create_assessment.return_value = (
                mock_assessment_result
            )

            # Act
            await keycloak_callback(
                code='test_code',
                state=encoded_state,
                request=mock_request,
                background_tasks=mock_background_tasks,
                user_authorizer=create_mock_user_authorizer(),
            )

            # Assert
            call_args = mock_recaptcha_service.create_assessment.call_args
            assert call_args[1]['user_ip'] == '192.168.1.2'

    @pytest.mark.asyncio
    async def test_login_uses_unknown_ip_when_client_is_none(
        self, mock_request, mock_background_tasks, create_keycloak_user_info
    ):
        """Test that 'unknown' IP is used when client is None."""
        # Arrange
        state_data = {
            'redirect_url': 'https://example.com',
            'recaptcha_token': 'test-token',
        }
        encoded_state = base64.urlsafe_b64encode(
            json.dumps(state_data).encode()
        ).decode()

        mock_request.headers = {}
        mock_request.client = None

        mock_assessment_result = MagicMock()
        mock_assessment_result.allowed = True

        with (
            patch('server.routes.auth.token_manager') as mock_token_manager,
            patch('server.routes.auth.recaptcha_service') as mock_recaptcha_service,
            patch('server.routes.auth.RECAPTCHA_SITE_KEY', 'test-site-key'),
            patch(
                'storage.user_authorization_store.UserAuthorizationStore'
            ) as mock_user_auth_store,
            patch('server.routes.auth.a_session_maker') as mock_session_maker,
            patch('server.routes.auth.set_response_cookie'),
            patch('server.routes.auth.get_analytics_service'),
            patch('storage.org_store.OrgStore.get_org_by_id', new_callable=AsyncMock),
            patch('server.routes.email.verify_email', new_callable=AsyncMock),
            patch('server.routes.auth.UserStore') as mock_user_store,
        ):
            mock_session = MagicMock()
            mock_session_maker.return_value.__enter__.return_value = mock_session
            mock_query = MagicMock()
            mock_session.query.return_value = mock_query
            mock_query.filter.return_value = mock_query
            mock_user_settings = MagicMock()
            mock_user_settings.accepted_tos = '2025-01-01'
            mock_query.first.return_value = mock_user_settings

            mock_token_manager.get_keycloak_tokens = AsyncMock(
                return_value=('test_access_token', 'test_refresh_token')
            )
            mock_token_manager.get_user_info = AsyncMock(
                return_value=create_keycloak_user_info(
                    sub='test_user_id',
                    preferred_username='test_user',
                    email='user@example.com',
                    identity_provider='github',
                    email_verified=True,
                )
            )
            mock_token_manager.get_idp_token_by_user_id = AsyncMock(
                return_value='stored_access_token'
            )
            mock_token_manager.store_idp_tokens = AsyncMock()
            mock_token_manager.validate_offline_token = AsyncMock(return_value=True)
            mock_token_manager.check_duplicate_base_email = AsyncMock(
                return_value=False
            )

            # Setup UserStore mocks
            mock_user = MagicMock()
            mock_user.id = 'test_user_id'
            mock_user.current_org_id = 'test_org_id'
            mock_user.accepted_tos = '2025-01-01'
            mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
            mock_user_store.create_user = AsyncMock(return_value=mock_user)
            mock_user_store.backfill_contact_name = AsyncMock()
            mock_user_store.backfill_user_email = AsyncMock()
            mock_user_store.grant_super_admin_if_listed = AsyncMock()
            mock_user_store.record_login = AsyncMock()

            mock_user_auth_store.get_authorization_type = AsyncMock(return_value=None)

            # Patch the module-level recaptcha_service instance
            mock_recaptcha_service.create_assessment.return_value = (
                mock_assessment_result
            )

            # Act
            await keycloak_callback(
                code='test_code',
                state=encoded_state,
                request=mock_request,
                background_tasks=mock_background_tasks,
                user_authorizer=create_mock_user_authorizer(),
            )

            # Assert
            call_args = mock_recaptcha_service.create_assessment.call_args
            assert call_args[1]['user_ip'] == 'unknown'

    @pytest.mark.asyncio
    async def test_login_includes_email_in_assessment(
        self, mock_request, mock_background_tasks, create_keycloak_user_info
    ):
        """Test that email is included in assessment when available."""
        # Arrange
        state_data = {
            'redirect_url': 'https://example.com',
            'recaptcha_token': 'test-token',
        }
        encoded_state = base64.urlsafe_b64encode(
            json.dumps(state_data).encode()
        ).decode()

        mock_assessment_result = MagicMock()
        mock_assessment_result.allowed = True

        with (
            patch('server.routes.auth.token_manager') as mock_token_manager,
            patch('server.routes.auth.recaptcha_service') as mock_recaptcha_service,
            patch('server.routes.auth.RECAPTCHA_SITE_KEY', 'test-site-key'),
            patch(
                'storage.user_authorization_store.UserAuthorizationStore'
            ) as mock_user_auth_store,
            patch('server.routes.auth.a_session_maker') as mock_session_maker,
            patch('server.routes.auth.set_response_cookie'),
            patch('server.routes.auth.get_analytics_service'),
            patch('storage.org_store.OrgStore.get_org_by_id', new_callable=AsyncMock),
            patch('server.routes.email.verify_email', new_callable=AsyncMock),
            patch('server.routes.auth.UserStore') as mock_user_store,
        ):
            mock_session = MagicMock()
            mock_session_maker.return_value.__enter__.return_value = mock_session
            mock_query = MagicMock()
            mock_session.query.return_value = mock_query
            mock_query.filter.return_value = mock_query
            mock_user_settings = MagicMock()
            mock_user_settings.accepted_tos = '2025-01-01'
            mock_query.first.return_value = mock_user_settings

            mock_token_manager.get_keycloak_tokens = AsyncMock(
                return_value=('test_access_token', 'test_refresh_token')
            )
            mock_token_manager.get_user_info = AsyncMock(
                return_value=create_keycloak_user_info(
                    sub='test_user_id',
                    preferred_username='test_user',
                    email='user@example.com',
                    identity_provider='github',
                    email_verified=True,
                )
            )
            mock_token_manager.get_idp_token_by_user_id = AsyncMock(
                return_value='stored_access_token'
            )
            mock_token_manager.store_idp_tokens = AsyncMock()
            mock_token_manager.validate_offline_token = AsyncMock(return_value=True)
            mock_token_manager.check_duplicate_base_email = AsyncMock(
                return_value=False
            )

            # Setup UserStore mocks
            mock_user = MagicMock()
            mock_user.id = 'test_user_id'
            mock_user.current_org_id = 'test_org_id'
            mock_user.accepted_tos = '2025-01-01'
            mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
            mock_user_store.create_user = AsyncMock(return_value=mock_user)
            mock_user_store.backfill_contact_name = AsyncMock()
            mock_user_store.backfill_user_email = AsyncMock()
            mock_user_store.grant_super_admin_if_listed = AsyncMock()
            mock_user_store.record_login = AsyncMock()

            mock_user_auth_store.get_authorization_type = AsyncMock(return_value=None)

            # Patch the module-level recaptcha_service instance
            mock_recaptcha_service.create_assessment.return_value = (
                mock_assessment_result
            )

            # Act
            await keycloak_callback(
                code='test_code',
                state=encoded_state,
                request=mock_request,
                background_tasks=mock_background_tasks,
                user_authorizer=create_mock_user_authorizer(),
            )

            # Assert
            call_args = mock_recaptcha_service.create_assessment.call_args
            assert call_args[1]['email'] == 'user@example.com'

    @pytest.mark.asyncio
    async def test_login_skips_recaptcha_when_site_key_not_configured(
        self, mock_request, mock_background_tasks, create_keycloak_user_info
    ):
        """Test that reCAPTCHA is skipped when RECAPTCHA_SITE_KEY is not configured."""
        # Arrange
        state_data = {
            'redirect_url': 'https://example.com',
            'recaptcha_token': 'test-token',
        }
        encoded_state = base64.urlsafe_b64encode(
            json.dumps(state_data).encode()
        ).decode()

        with (
            patch('server.routes.auth.token_manager') as mock_token_manager,
            patch('server.routes.auth.recaptcha_service') as mock_recaptcha_service,
            patch('server.routes.auth.RECAPTCHA_SITE_KEY', ''),
            patch('server.routes.auth.a_session_maker') as mock_session_maker,
            patch(
                'storage.user_authorization_store.UserAuthorizationStore'
            ) as mock_user_auth_store,
            patch('server.routes.auth.set_response_cookie'),
            patch('server.routes.auth.get_analytics_service'),
            patch('storage.org_store.OrgStore.get_org_by_id', new_callable=AsyncMock),
            patch('server.routes.email.verify_email', new_callable=AsyncMock),
            patch('server.routes.auth.UserStore') as mock_user_store,
        ):
            mock_session = MagicMock()
            mock_session_maker.return_value.__enter__.return_value = mock_session
            mock_query = MagicMock()
            mock_session.query.return_value = mock_query
            mock_query.filter.return_value = mock_query
            mock_user_settings = MagicMock()
            mock_user_settings.accepted_tos = '2025-01-01'
            mock_query.first.return_value = mock_user_settings

            mock_token_manager.get_keycloak_tokens = AsyncMock(
                return_value=('test_access_token', 'test_refresh_token')
            )
            mock_token_manager.get_user_info = AsyncMock(
                return_value=create_keycloak_user_info(
                    sub='test_user_id',
                    preferred_username='test_user',
                    email='user@example.com',
                    identity_provider='github',
                    email_verified=True,
                )
            )
            mock_token_manager.get_idp_token_by_user_id = AsyncMock(
                return_value='stored_access_token'
            )
            mock_token_manager.store_idp_tokens = AsyncMock()
            mock_token_manager.validate_offline_token = AsyncMock(return_value=True)
            mock_token_manager.check_duplicate_base_email = AsyncMock(
                return_value=False
            )

            # Setup UserStore mocks
            mock_user = MagicMock()
            mock_user.id = 'test_user_id'
            mock_user.current_org_id = 'test_org_id'
            mock_user.accepted_tos = '2025-01-01'
            mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
            mock_user_store.create_user = AsyncMock(return_value=mock_user)
            mock_user_store.backfill_contact_name = AsyncMock()
            mock_user_store.backfill_user_email = AsyncMock()
            mock_user_store.grant_super_admin_if_listed = AsyncMock()
            mock_user_store.record_login = AsyncMock()

            mock_user_auth_store.get_authorization_type = AsyncMock(return_value=None)

            # Act
            await keycloak_callback(
                code='test_code',
                state=encoded_state,
                request=mock_request,
                background_tasks=mock_background_tasks,
                user_authorizer=create_mock_user_authorizer(),
            )

            # Assert
            mock_recaptcha_service.create_assessment.assert_not_called()

    @pytest.mark.asyncio
    async def test_login_skips_recaptcha_when_token_is_missing(
        self, mock_request, mock_background_tasks, create_keycloak_user_info
    ):
        """Test that reCAPTCHA is skipped when token is missing from state."""
        # Arrange
        state = 'https://example.com'  # Old format without token

        with (
            patch('server.routes.auth.token_manager') as mock_token_manager,
            patch('server.routes.auth.recaptcha_service') as mock_recaptcha_service,
            patch('server.routes.auth.RECAPTCHA_SITE_KEY', 'test-site-key'),
            patch('server.routes.auth.a_session_maker') as mock_session_maker,
            patch(
                'storage.user_authorization_store.UserAuthorizationStore'
            ) as mock_user_auth_store,
            patch('server.routes.auth.set_response_cookie'),
            patch('server.routes.auth.get_analytics_service'),
            patch('storage.org_store.OrgStore.get_org_by_id', new_callable=AsyncMock),
            patch('server.routes.email.verify_email', new_callable=AsyncMock),
            patch('server.routes.auth.UserStore') as mock_user_store,
        ):
            mock_session = MagicMock()
            mock_session_maker.return_value.__enter__.return_value = mock_session
            mock_query = MagicMock()
            mock_session.query.return_value = mock_query
            mock_query.filter.return_value = mock_query
            mock_user_settings = MagicMock()
            mock_user_settings.accepted_tos = '2025-01-01'
            mock_query.first.return_value = mock_user_settings

            mock_token_manager.get_keycloak_tokens = AsyncMock(
                return_value=('test_access_token', 'test_refresh_token')
            )
            mock_token_manager.get_user_info = AsyncMock(
                return_value=create_keycloak_user_info(
                    sub='test_user_id',
                    preferred_username='test_user',
                    email='user@example.com',
                    identity_provider='github',
                    email_verified=True,
                )
            )
            mock_token_manager.get_idp_token_by_user_id = AsyncMock(
                return_value='stored_access_token'
            )
            mock_token_manager.store_idp_tokens = AsyncMock()
            mock_token_manager.validate_offline_token = AsyncMock(return_value=True)
            mock_token_manager.check_duplicate_base_email = AsyncMock(
                return_value=False
            )

            # Setup UserStore mocks
            mock_user = MagicMock()
            mock_user.id = 'test_user_id'
            mock_user.current_org_id = 'test_org_id'
            mock_user.accepted_tos = '2025-01-01'
            mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
            mock_user_store.create_user = AsyncMock(return_value=mock_user)
            mock_user_store.backfill_contact_name = AsyncMock()
            mock_user_store.backfill_user_email = AsyncMock()
            mock_user_store.grant_super_admin_if_listed = AsyncMock()
            mock_user_store.record_login = AsyncMock()

            mock_user_auth_store.get_authorization_type = AsyncMock(return_value=None)

            # Act
            await keycloak_callback(
                code='test_code',
                state=state,
                request=mock_request,
                background_tasks=mock_background_tasks,
                user_authorizer=create_mock_user_authorizer(),
            )

            # Assert
            mock_recaptcha_service.create_assessment.assert_not_called()

    @pytest.mark.asyncio
    async def test_login_fails_open_when_recaptcha_raises(
        self, mock_request, mock_background_tasks, create_keycloak_user_info
    ):
        """Test that login proceeds (fail open) when reCAPTCHA service throws exception."""
        # Arrange
        state_data = {
            'redirect_url': 'https://example.com',
            'recaptcha_token': 'test-token',
        }
        encoded_state = base64.urlsafe_b64encode(
            json.dumps(state_data).encode()
        ).decode()

        with (
            patch('server.routes.auth.token_manager') as mock_token_manager,
            patch('server.routes.auth.recaptcha_service') as mock_recaptcha_service,
            patch('server.routes.auth.RECAPTCHA_SITE_KEY', 'test-site-key'),
            patch('server.routes.auth.a_session_maker') as mock_session_maker,
            patch(
                'storage.user_authorization_store.UserAuthorizationStore'
            ) as mock_user_auth_store,
            patch('server.routes.auth.set_response_cookie'),
            patch('server.routes.auth.get_analytics_service'),
            patch('storage.org_store.OrgStore.get_org_by_id', new_callable=AsyncMock),
            patch('server.routes.auth.logger') as mock_logger,
            patch('server.routes.auth.UserStore') as mock_user_store,
        ):
            mock_session = MagicMock()
            mock_session_maker.return_value.__enter__.return_value = mock_session
            mock_query = MagicMock()
            mock_session.query.return_value = mock_query
            mock_query.filter.return_value = mock_query
            mock_user_settings = MagicMock()
            mock_user_settings.accepted_tos = '2025-01-01'
            mock_query.first.return_value = mock_user_settings

            mock_token_manager.get_keycloak_tokens = AsyncMock(
                return_value=('test_access_token', 'test_refresh_token')
            )
            mock_token_manager.get_user_info = AsyncMock(
                return_value=create_keycloak_user_info(
                    sub='test_user_id',
                    preferred_username='test_user',
                    email='user@example.com',
                    identity_provider='github',
                    email_verified=True,
                )
            )
            mock_token_manager.get_idp_token_by_user_id = AsyncMock(
                return_value='stored_access_token'
            )
            mock_token_manager.store_idp_tokens = AsyncMock()
            mock_token_manager.validate_offline_token = AsyncMock(return_value=True)
            mock_token_manager.check_duplicate_base_email = AsyncMock(
                return_value=False
            )

            # Setup UserStore mocks
            mock_user = MagicMock()
            mock_user.id = 'test_user_id'
            mock_user.current_org_id = 'test_org_id'
            mock_user.accepted_tos = '2025-01-01'
            mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
            mock_user_store.create_user = AsyncMock(return_value=mock_user)
            mock_user_store.backfill_contact_name = AsyncMock()
            mock_user_store.backfill_user_email = AsyncMock()
            mock_user_store.grant_super_admin_if_listed = AsyncMock()
            mock_user_store.record_login = AsyncMock()

            mock_user_auth_store.get_authorization_type = AsyncMock(return_value=None)

            mock_recaptcha_service.create_assessment.side_effect = Exception(
                'Service error'
            )

            # Act
            result = await keycloak_callback(
                code='test_code',
                state=encoded_state,
                request=mock_request,
                background_tasks=mock_background_tasks,
                user_authorizer=create_mock_user_authorizer(),
            )

            # Assert
            assert isinstance(result, RedirectResponse)
            # Check that reCAPTCHA error was logged (may be called multiple times due to other errors)
            recaptcha_error_calls = [
                call
                for call in mock_logger.exception.call_args_list
                if 'reCAPTCHA verification error' in str(call)
            ]
            assert len(recaptcha_error_calls) > 0

    @pytest.mark.asyncio
    async def test_login_logs_warning_when_recaptcha_blocks(
        self, mock_request, mock_background_tasks, create_keycloak_user_info
    ):
        """Test that warning is logged when reCAPTCHA blocks user."""
        # Arrange
        state_data = {
            'redirect_url': 'https://example.com',
            'recaptcha_token': 'test-token',
        }
        encoded_state = base64.urlsafe_b64encode(
            json.dumps(state_data).encode()
        ).decode()

        mock_assessment_result = MagicMock()
        mock_assessment_result.allowed = False
        mock_assessment_result.score = 0.2

        with (
            patch('server.routes.auth.token_manager') as mock_token_manager,
            patch('server.routes.auth.recaptcha_service') as mock_recaptcha_service,
            patch('server.routes.auth.RECAPTCHA_SITE_KEY', 'test-site-key'),
            patch(
                'storage.user_authorization_store.UserAuthorizationStore'
            ) as mock_user_auth_store,
            patch('server.routes.auth.logger') as mock_logger,
            patch('server.routes.email.verify_email', new_callable=AsyncMock),
            patch('server.routes.auth.UserStore') as mock_user_store,
        ):
            mock_token_manager.get_keycloak_tokens = AsyncMock(
                return_value=('test_access_token', 'test_refresh_token')
            )
            mock_token_manager.get_user_info = AsyncMock(
                return_value=create_keycloak_user_info(
                    sub='test_user_id',
                    preferred_username='test_user',
                    email='user@example.com',
                )
            )
            mock_token_manager.check_duplicate_base_email = AsyncMock(
                return_value=False
            )

            # Setup UserStore mocks
            mock_user = MagicMock()
            mock_user.id = 'test_user_id'
            mock_user.current_org_id = 'test_org_id'
            mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
            mock_user_store.create_user = AsyncMock(return_value=mock_user)
            mock_user_store.backfill_contact_name = AsyncMock()
            mock_user_store.backfill_user_email = AsyncMock()
            mock_user_store.grant_super_admin_if_listed = AsyncMock()
            mock_user_store.record_login = AsyncMock()

            mock_user_auth_store.get_authorization_type = AsyncMock(return_value=None)

            # Patch the module-level recaptcha_service instance
            mock_recaptcha_service.create_assessment.return_value = (
                mock_assessment_result
            )

            # Act
            await keycloak_callback(
                code='test_code',
                state=encoded_state,
                request=mock_request,
                background_tasks=mock_background_tasks,
                user_authorizer=create_mock_user_authorizer(),
            )

            # Assert
            mock_logger.warning.assert_called_once()
            call_kwargs = mock_logger.warning.call_args
            assert call_kwargs[0][0] == 'recaptcha_blocked_at_callback'
            assert call_kwargs[1]['extra']['score'] == 0.2
            assert call_kwargs[1]['extra']['user_id'] == 'test_user_id'


@pytest.mark.asyncio
async def test_keycloak_callback_calls_backfill_user_email_for_existing_user(
    mock_request, mock_background_tasks, create_keycloak_user_info
):
    """When an existing user logs in, backfill_user_email should be called."""
    user_info = create_keycloak_user_info(
        sub='test_user_id',
        preferred_username='test_user',
        identity_provider='github',
        email='test@example.com',
        email_verified=True,
    )

    with (
        patch('server.routes.auth.token_manager') as mock_token_manager,
        patch('server.routes.auth.set_response_cookie'),
        patch('server.routes.auth.UserStore') as mock_user_store,
        patch('server.routes.auth.get_analytics_service'),
        patch('storage.org_store.OrgStore.get_org_by_id', new_callable=AsyncMock),
    ):
        mock_user = MagicMock()
        mock_user.id = 'test_user_id'
        mock_user.current_org_id = 'test_org_id'
        mock_user.accepted_tos = '2025-01-01'

        mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
        mock_user_store.create_user = AsyncMock(return_value=mock_user)
        mock_user_store.backfill_contact_name = AsyncMock()
        mock_user_store.backfill_user_email = AsyncMock()
        mock_user_store.grant_super_admin_if_listed = AsyncMock()
        mock_user_store.record_login = AsyncMock()

        mock_token_manager.get_keycloak_tokens = AsyncMock(
            return_value=('test_access_token', 'test_refresh_token')
        )
        mock_token_manager.get_user_info = AsyncMock(return_value=user_info)
        mock_token_manager.get_idp_token_by_user_id = AsyncMock(
            return_value='stored_access_token'
        )
        mock_token_manager.store_idp_tokens = AsyncMock()
        mock_token_manager.validate_offline_token = AsyncMock(return_value=True)
        mock_token_manager.check_duplicate_base_email = AsyncMock(return_value=False)

        result = await keycloak_callback(
            code='test_code',
            state='test_state',
            request=mock_request,
            background_tasks=mock_background_tasks,
            user_authorizer=create_mock_user_authorizer(),
        )

        assert isinstance(result, RedirectResponse)
        assert result.status_code == 302

        # backfill_user_email should have been called with the user_id and user_info dict
        mock_user_store.backfill_user_email.assert_called_once_with(
            'test_user_id', user_info.model_dump(exclude_none=True)
        )


@pytest.mark.parametrize(
    ('body', 'expected'),
    [
        (
            {'signup_entry_source': 'docs', 'utm_campaign': 'launch'},
            ('docs', {'utm_campaign': 'launch'}),
        ),
        (
            {
                'signup_entry_source': 'spoofed',
                'utm_campaign': 'https://example.com/?token=private',
                'utm_source': 'user@example.com',
            },
            ('direct_or_unknown', {}),
        ),
        ({'signup_entry_source': ['local_canvas']}, ('direct_or_unknown', {})),
    ],
)
def test_parse_signup_attribution_allows_only_safe_values(body, expected):
    assert _parse_signup_attribution(body) == expected


@pytest.mark.asyncio
async def test_accept_tos_tracks_only_first_signup_with_validated_entry(mock_request):
    test_user_id = '12345678-1234-5678-1234-567812345678'
    user = MagicMock()
    user.accepted_tos = None
    user.current_org_id = None
    user.role_id = None
    user.email = 'user@example.com'
    result = MagicMock()
    result.scalar_one_or_none.return_value = user
    session = AsyncMock()
    session.execute.return_value = result
    context = AsyncMock()
    context.__aenter__.return_value = session
    context.__aexit__.return_value = None
    auth = MagicMock(spec=SaasUserAuth)
    auth.oauth_v2_cookie = True
    auth.get_user_id = AsyncMock(return_value=test_user_id)
    auth.access_token_expires_at = None
    auth.idp_provider_id = None
    auth.idp_refresh_token_expires_at = None
    mock_request.json = AsyncMock(
        return_value={
            'redirect_url': '/offline',
            'accepted_documents': list(CLOUD_LEGAL_DOCUMENT_VERSIONS),
            'signup_entry_source': 'local_canvas',
            'utm_source': 'newsletter',
        }
    )

    with (
        patch('server.routes.auth.get_user_auth', AsyncMock(return_value=auth)),
        patch('server.routes.auth.a_session_maker', return_value=context),
        patch('server.routes.auth.get_analytics_service') as get_analytics,
        patch('server.auth.provider_identity.set_oauth_v2_cookie'),
    ):
        first = await accept_tos(mock_request)
        second = await accept_tos(mock_request)

    assert first.status_code == second.status_code == status.HTTP_200_OK
    get_analytics.return_value.track_user_signed_up.assert_called_once()
    kwargs = get_analytics.return_value.track_user_signed_up.call_args.kwargs
    assert kwargs['ctx'].user_id == test_user_id
    assert kwargs['ctx'].consented is True
    assert kwargs['email_domain'] == 'example.com'
    assert kwargs['signup_entry_source'] == 'local_canvas'
    assert kwargs['campaign'] == {'utm_source': 'newsletter'}
    assert kwargs['is_super_admin'] is False
    assert kwargs['is_instance_setup_user'] is False
    get_analytics.return_value.set_person_properties.assert_called_once()
    properties = get_analytics.return_value.set_person_properties.call_args.kwargs[
        'properties'
    ]
    assert properties['email'] == 'user@example.com'
    assert properties['signed_up_at']


@pytest.mark.asyncio
async def test_accept_tos_stores_timezone_naive_datetime(mock_request):
    """Test that accept_tos stores a timezone-naive datetime for database compatibility."""
    # Arrange
    test_user_id = '12345678-1234-5678-1234-567812345678'

    mock_user = MagicMock()
    mock_user.id = test_user_id

    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = mock_user

    mock_session = AsyncMock()
    mock_session.execute.return_value = mock_result
    mock_session.commit = AsyncMock()

    mock_session_context = AsyncMock()
    mock_session_context.__aenter__.return_value = mock_session
    mock_session_context.__aexit__.return_value = None

    mock_user_auth = MagicMock(spec=SaasUserAuth)
    mock_user_auth.oauth_v2_cookie = False
    mock_user_auth.get_access_token = AsyncMock(
        return_value=SecretStr('test_access_token')
    )
    mock_user_auth.refresh_token = SecretStr('test_refresh_token')
    mock_user_auth.get_user_id = AsyncMock(return_value=test_user_id)

    mock_request.json = AsyncMock(
        return_value={
            'redirect_url': 'http://example.com',
            'accepted_documents': list(CLOUD_LEGAL_DOCUMENT_VERSIONS),
        }
    )

    with (
        patch(
            'server.routes.auth.get_user_auth', AsyncMock(return_value=mock_user_auth)
        ),
        patch('server.routes.auth.a_session_maker', return_value=mock_session_context),
        patch('server.routes.auth.set_response_cookie'),
        patch(
            'server.routes.auth._get_post_auth_redirect',
            AsyncMock(return_value='http://example.com'),
        ),
    ):
        # Act
        result = await accept_tos(mock_request)

        # Assert
        assert isinstance(result, JSONResponse)
        assert result.status_code == status.HTTP_200_OK
        # The datetime assigned to user.accepted_tos must be timezone-naive
        # (compatible with TIMESTAMP WITHOUT TIME ZONE database column)
        assert mock_user.accepted_tos.tzinfo is None


@pytest.mark.asyncio
async def test_accept_tos_preserves_offline_flow_redirect(mock_request):
    """Test that accept_tos does not override redirect_url when it's the offline token flow."""
    # Arrange
    test_user_id = '12345678-1234-5678-1234-567812345678'
    offline_redirect_url = 'https://auth.example.com/realms/test/protocol/openid-connect/auth?redirect_uri=https://example.com/oauth/keycloak/offline/callback'

    mock_user = MagicMock()
    mock_user.id = test_user_id

    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = mock_user

    mock_session = AsyncMock()
    mock_session.execute.return_value = mock_result
    mock_session.commit = AsyncMock()

    mock_session_context = AsyncMock()
    mock_session_context.__aenter__.return_value = mock_session
    mock_session_context.__aexit__.return_value = None

    mock_user_auth = MagicMock(spec=SaasUserAuth)
    mock_user_auth.oauth_v2_cookie = False
    mock_user_auth.get_access_token = AsyncMock(
        return_value=SecretStr('test_access_token')
    )
    mock_user_auth.refresh_token = SecretStr('test_refresh_token')
    mock_user_auth.get_user_id = AsyncMock(return_value=test_user_id)

    mock_request.json = AsyncMock(
        return_value={
            'redirect_url': offline_redirect_url,
            'accepted_documents': list(CLOUD_LEGAL_DOCUMENT_VERSIONS),
        }
    )

    mock_get_post_auth_redirect = AsyncMock(return_value='http://example.com/install')

    with (
        patch(
            'server.routes.auth.get_user_auth', AsyncMock(return_value=mock_user_auth)
        ),
        patch('server.routes.auth.a_session_maker', return_value=mock_session_context),
        patch('server.routes.auth.set_response_cookie'),
        patch(
            'server.routes.auth._get_post_auth_redirect',
            mock_get_post_auth_redirect,
        ),
    ):
        # Act
        result = await accept_tos(mock_request)

        # Assert
        assert isinstance(result, JSONResponse)
        assert result.status_code == status.HTTP_200_OK

        # _get_post_auth_redirect should NOT be called for offline flow
        mock_get_post_auth_redirect.assert_not_called()

        # The redirect_url should be preserved (not overridden by the post-auth redirect)
        import json

        response_body = json.loads(result.body.decode())
        assert response_body['redirect_url'] == offline_redirect_url


@pytest.mark.asyncio
async def test_accept_tos_succeeds_for_oauth_v2_cookie_session_without_tokens(
    mock_request,
):
    """SAML/oauth_v2/integrated-IDP sessions carry no access/refresh token at
    all (``saas_user_auth_from_oauth_v2_cookie`` always sets
    ``refresh_token=SecretStr('')``, and ``get_access_token()`` returns
    ``None`` whenever the IDP has no token to refresh, e.g. SAML). This must
    not be treated as "missing authentication state" -- ``user_id`` alone is
    sufficient, and the small ``openhands_auth`` cookie (not the legacy
    ``keycloak_auth`` one) must be the one re-minted.
    """
    test_user_id = '12345678-1234-5678-1234-567812345678'

    mock_user = MagicMock()
    mock_user.id = test_user_id

    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = mock_user

    mock_session = AsyncMock()
    mock_session.execute.return_value = mock_result
    mock_session.commit = AsyncMock()

    mock_session_context = AsyncMock()
    mock_session_context.__aenter__.return_value = mock_session
    mock_session_context.__aexit__.return_value = None

    mock_user_auth = MagicMock(spec=SaasUserAuth)
    mock_user_auth.oauth_v2_cookie = True
    mock_user_auth.get_access_token = AsyncMock(return_value=None)
    mock_user_auth.refresh_token = SecretStr('')
    mock_user_auth.get_user_id = AsyncMock(return_value=test_user_id)
    mock_user_auth.idp_provider_id = 7
    mock_user_auth.access_token_expires_at = None
    mock_user_auth.idp_refresh_token_expires_at = None

    mock_request.json = AsyncMock(
        return_value={
            'redirect_url': 'http://example.com',
            'accepted_documents': list(CLOUD_LEGAL_DOCUMENT_VERSIONS),
        }
    )

    with (
        patch(
            'server.routes.auth.get_user_auth', AsyncMock(return_value=mock_user_auth)
        ),
        patch('server.routes.auth.a_session_maker', return_value=mock_session_context),
        patch(
            'server.auth.provider_identity.set_oauth_v2_cookie'
        ) as mock_set_oauth_v2_cookie,
        patch('server.routes.auth.set_response_cookie') as mock_set_response_cookie,
        patch(
            'server.routes.auth._get_post_auth_redirect',
            AsyncMock(return_value='http://example.com'),
        ),
    ):
        result = await accept_tos(mock_request)

    assert isinstance(result, JSONResponse)
    assert result.status_code == status.HTTP_200_OK
    mock_set_response_cookie.assert_not_called()
    mock_set_oauth_v2_cookie.assert_called_once()
    call_kwargs = mock_set_oauth_v2_cookie.call_args.kwargs
    assert call_kwargs['user_id'] == test_user_id
    assert call_kwargs['accepted_tos'] is True
    assert call_kwargs['idp_provider_id'] == 7


@pytest.mark.asyncio
async def test_accept_tos_rejects_oauth_v2_cookie_session_without_user_id(
    mock_request,
):
    """Even for an oauth_v2/SAML session, a missing ``user_id`` is still a
    hard 401 -- the relaxed precondition only drops the token requirement,
    never the identity check."""
    mock_user_auth = MagicMock(spec=SaasUserAuth)
    mock_user_auth.oauth_v2_cookie = True
    mock_user_auth.get_access_token = AsyncMock(return_value=None)
    mock_user_auth.refresh_token = SecretStr('')
    mock_user_auth.get_user_id = AsyncMock(return_value=None)

    with patch(
        'server.routes.auth.get_user_auth', AsyncMock(return_value=mock_user_auth)
    ):
        result = await accept_tos(mock_request)

    assert isinstance(result, JSONResponse)
    assert result.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.asyncio
async def test_accept_tos_rejects_legacy_cookie_session_without_tokens(mock_request):
    """A legacy (non-oauth_v2) session still requires real access/refresh
    tokens, since the ``keycloak_auth`` cookie it re-mints IS that triple."""
    mock_user_auth = MagicMock(spec=SaasUserAuth)
    mock_user_auth.oauth_v2_cookie = False
    mock_user_auth.get_access_token = AsyncMock(return_value=None)
    mock_user_auth.refresh_token = SecretStr('')
    mock_user_auth.get_user_id = AsyncMock(
        return_value='12345678-1234-5678-1234-567812345678'
    )

    with patch(
        'server.routes.auth.get_user_auth', AsyncMock(return_value=mock_user_auth)
    ):
        result = await accept_tos(mock_request)

    assert isinstance(result, JSONResponse)
    assert result.status_code == status.HTTP_401_UNAUTHORIZED


# ---------------------------------------------------------------------------
# Tests for _get_user_orgs_with_data helper function
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_user_orgs_with_data_returns_orgs():
    """_get_user_orgs_with_data returns list of Org objects for given org_member_ids."""
    from uuid import uuid4

    from server.routes.auth import _get_user_orgs_with_data

    org_id_1 = uuid4()
    org_id_2 = uuid4()

    mock_org_1 = MagicMock()
    mock_org_1.id = org_id_1
    mock_org_1.name = 'Org 1'

    mock_org_2 = MagicMock()
    mock_org_2.id = org_id_2
    mock_org_2.name = 'Org 2'

    with patch(
        'storage.org_store.OrgStore.get_orgs_by_ids',
        new_callable=AsyncMock,
        return_value=[mock_org_1, mock_org_2],
    ):
        result = await _get_user_orgs_with_data('user-123', [org_id_1, org_id_2])

    assert len(result) == 2
    assert result[0].name == 'Org 1'
    assert result[1].name == 'Org 2'


@pytest.mark.asyncio
async def test_get_user_orgs_with_data_returns_only_found_orgs():
    """_get_user_orgs_with_data returns only orgs that exist."""
    from uuid import uuid4

    from server.routes.auth import _get_user_orgs_with_data

    org_id_1 = uuid4()
    org_id_2 = uuid4()

    mock_org_1 = MagicMock()
    mock_org_1.id = org_id_1
    mock_org_1.name = 'Org 1'

    # get_orgs_by_ids only returns orgs that exist (org_id_2 not found)
    with patch(
        'storage.org_store.OrgStore.get_orgs_by_ids',
        new_callable=AsyncMock,
        return_value=[mock_org_1],
    ):
        result = await _get_user_orgs_with_data('user-123', [org_id_1, org_id_2])

    assert len(result) == 1
    assert result[0].name == 'Org 1'


@pytest.mark.asyncio
async def test_get_user_orgs_with_data_handles_exception_gracefully():
    """_get_user_orgs_with_data catches exceptions and returns empty list."""
    from uuid import uuid4

    from server.routes.auth import _get_user_orgs_with_data

    org_id_1 = uuid4()
    org_id_2 = uuid4()

    with patch(
        'storage.org_store.OrgStore.get_orgs_by_ids',
        new_callable=AsyncMock,
        side_effect=RuntimeError('Database error'),
    ):
        result = await _get_user_orgs_with_data('user-123', [org_id_1, org_id_2])

    # Should return empty list on exception
    assert result == []


@pytest.mark.asyncio
async def test_get_user_orgs_with_data_returns_empty_list_for_empty_input():
    """_get_user_orgs_with_data returns empty list when no org_member_ids provided."""
    from server.routes.auth import _get_user_orgs_with_data

    result = await _get_user_orgs_with_data('user-123', [])
    assert result == []


# ---------------------------------------------------------------------------
# Tests for _track_login_analytics_background helper function
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_track_login_analytics_background_calls_identify_and_track():
    """_track_login_analytics_background calls identify_user and track_user_logged_in."""
    from uuid import uuid4

    from server.routes.auth import _track_login_analytics_background

    current_org_id = uuid4()
    org_member_id = uuid4()

    mock_analytics = MagicMock()
    mock_analytics.identify_user = MagicMock()
    mock_analytics.track_user_logged_in = MagicMock()

    mock_org = MagicMock()
    mock_org.id = org_member_id
    mock_org.name = 'Test Org'

    with (
        patch('server.routes.auth.get_analytics_service', return_value=mock_analytics),
        patch(
            'storage.org_store.OrgStore.get_org_by_id',
            new_callable=AsyncMock,
            return_value=mock_org,
        ),
        patch(
            'storage.org_store.OrgStore.get_orgs_by_ids',
            new_callable=AsyncMock,
            return_value=[mock_org],
        ),
        patch(
            'storage.org_member_store.OrgMemberStore.get_org_members_count',
            new_callable=AsyncMock,
            return_value=5,
        ),
    ):
        await _track_login_analytics_background(
            user_id='user-123',
            email='user@example.com',
            idp='github',
            current_org_id=current_org_id,
            org_member_ids=[org_member_id],
            consented=True,
        )

    mock_analytics.identify_user.assert_called_once()
    mock_analytics.track_user_logged_in.assert_called_once()

    # Verify identify_user call
    identify_kwargs = mock_analytics.identify_user.call_args.kwargs
    assert identify_kwargs['ctx'].user_id == 'user-123'
    assert identify_kwargs['ctx'].consented is True
    assert identify_kwargs['email'] == 'user@example.com'
    assert identify_kwargs['idp'] == 'github'

    # Verify track_user_logged_in call
    track_kwargs = mock_analytics.track_user_logged_in.call_args.kwargs
    assert track_kwargs['ctx'].user_id == 'user-123'
    assert track_kwargs['ctx'].consented is True
    assert track_kwargs['idp'] == 'github'


@pytest.mark.asyncio
async def test_track_login_analytics_background_skips_when_no_analytics_service():
    """_track_login_analytics_background returns early when analytics service is None."""
    from server.routes.auth import _track_login_analytics_background

    with patch('server.routes.auth.get_analytics_service', return_value=None):
        # Should not raise
        await _track_login_analytics_background(
            user_id='user-123',
            email='user@example.com',
            idp='github',
            current_org_id=None,
            org_member_ids=[],
            consented=True,
        )


@pytest.mark.asyncio
async def test_track_login_analytics_background_handles_org_id_none():
    """_track_login_analytics_background handles None current_org_id."""
    from server.routes.auth import _track_login_analytics_background

    mock_analytics = MagicMock()
    mock_analytics.identify_user = MagicMock()
    mock_analytics.track_user_logged_in = MagicMock()

    with patch('server.routes.auth.get_analytics_service', return_value=mock_analytics):
        await _track_login_analytics_background(
            user_id='user-123',
            email='user@example.com',
            idp='github',
            current_org_id=None,
            org_member_ids=[],
            consented=True,
        )

    identify_kwargs = mock_analytics.identify_user.call_args.kwargs
    assert identify_kwargs['ctx'].org_id is None
    assert identify_kwargs['org_name'] is None


@pytest.mark.asyncio
async def test_track_login_analytics_background_handles_exception_gracefully():
    """_track_login_analytics_background catches exceptions and does not raise."""
    from server.routes.auth import _track_login_analytics_background

    mock_analytics = MagicMock()
    mock_analytics.identify_user.side_effect = RuntimeError('PostHog error')

    with patch('server.routes.auth.get_analytics_service', return_value=mock_analytics):
        # Should not raise
        await _track_login_analytics_background(
            user_id='user-123',
            email='user@example.com',
            idp='github',
            current_org_id=None,
            org_member_ids=[],
            consented=True,
        )


@pytest.mark.asyncio
async def test_track_login_analytics_background_builds_orgs_data_with_member_count():
    """_track_login_analytics_background builds orgs_data list with member counts."""
    from uuid import uuid4

    from server.routes.auth import _track_login_analytics_background

    org_id = uuid4()

    mock_analytics = MagicMock()
    mock_analytics.identify_user = MagicMock()
    mock_analytics.track_user_logged_in = MagicMock()

    mock_org = MagicMock()
    mock_org.id = org_id
    mock_org.name = 'Test Org'

    with (
        patch('server.routes.auth.get_analytics_service', return_value=mock_analytics),
        patch(
            'storage.org_store.OrgStore.get_org_by_id',
            new_callable=AsyncMock,
            return_value=mock_org,
        ),
        patch(
            'storage.org_store.OrgStore.get_orgs_by_ids',
            new_callable=AsyncMock,
            return_value=[mock_org],
        ),
        patch(
            'storage.org_member_store.OrgMemberStore.get_org_members_count',
            new_callable=AsyncMock,
            return_value=10,
        ),
    ):
        await _track_login_analytics_background(
            user_id='user-123',
            email='user@example.com',
            idp='github',
            current_org_id=None,
            org_member_ids=[org_id],
            consented=True,
        )

    identify_kwargs = mock_analytics.identify_user.call_args.kwargs
    orgs = identify_kwargs['orgs']
    assert len(orgs) == 1
    assert orgs[0]['id'] == str(org_id)
    assert orgs[0]['name'] == 'Test Org'
    assert orgs[0]['member_count'] == 10


@pytest.mark.asyncio
async def test_track_login_analytics_background_handles_member_count_error():
    """_track_login_analytics_background sets member_count to None on error."""
    from uuid import uuid4

    from server.routes.auth import _track_login_analytics_background

    org_id = uuid4()

    mock_analytics = MagicMock()
    mock_analytics.identify_user = MagicMock()
    mock_analytics.track_user_logged_in = MagicMock()

    mock_org = MagicMock()
    mock_org.id = org_id
    mock_org.name = 'Test Org'

    with (
        patch('server.routes.auth.get_analytics_service', return_value=mock_analytics),
        patch(
            'storage.org_store.OrgStore.get_org_by_id',
            new_callable=AsyncMock,
            return_value=mock_org,
        ),
        patch(
            'storage.org_store.OrgStore.get_orgs_by_ids',
            new_callable=AsyncMock,
            return_value=[mock_org],
        ),
        patch(
            'storage.org_member_store.OrgMemberStore.get_org_members_count',
            new_callable=AsyncMock,
            side_effect=RuntimeError('DB error'),
        ),
    ):
        await _track_login_analytics_background(
            user_id='user-123',
            email='user@example.com',
            idp='github',
            current_org_id=None,
            org_member_ids=[org_id],
            consented=True,
        )

    identify_kwargs = mock_analytics.identify_user.call_args.kwargs
    orgs = identify_kwargs['orgs']
    assert len(orgs) == 1
    assert orgs[0]['member_count'] is None


def _create_link_state(redirect_url: str, link_provider: str) -> str:
    """Build the OAuth state the frontend sends for a post-auth provider link."""
    return base64.urlsafe_b64encode(
        json.dumps(
            {'redirect_url': redirect_url, 'link_provider': link_provider}
        ).encode()
    ).decode()


def _create_link_callback_mocks(create_keycloak_user_info):
    """Mocks for the link-return leg: a signed-in user with TOS accepted."""
    mock_user = MagicMock()
    mock_user.id = 'test_user_id'
    mock_user.current_org_id = 'test_org_id'
    mock_user.accepted_tos = '2025-01-01'

    mock_token_manager = MagicMock()
    mock_token_manager.get_keycloak_tokens = AsyncMock(
        return_value=('test_access_token', 'test_refresh_token')
    )
    mock_token_manager.get_user_info = AsyncMock(
        return_value=create_keycloak_user_info(
            sub='test_user_id',
            identity_provider='enterprise_sso:saml',
            email_verified=True,
        )
    )
    mock_token_manager.store_idp_tokens = AsyncMock()
    mock_token_manager.validate_offline_token = AsyncMock(return_value=True)

    mock_user_store = MagicMock()
    mock_user_store.get_user_by_id = AsyncMock(return_value=mock_user)
    mock_user_store.backfill_contact_name = AsyncMock()
    mock_user_store.backfill_user_email = AsyncMock()
    mock_user_store.grant_super_admin_if_listed = AsyncMock()

    return mock_token_manager, mock_user_store


@pytest.mark.asyncio
async def test_keycloak_callback_link_return_stores_provider_tokens(
    mock_request, mock_background_tasks, create_keycloak_user_info
):
    """A successful idp_link return stores the linked provider's tokens and
    redirects back without running the login side effects."""
    # Arrange
    mock_token_manager, mock_user_store = _create_link_callback_mocks(
        create_keycloak_user_info
    )
    redirect_url = 'https://app.example.com/settings/integrations'

    with (
        patch('server.routes.auth.token_manager', mock_token_manager),
        patch('server.routes.auth.UserStore', mock_user_store),
        patch('server.routes.auth.set_response_cookie') as mock_set_cookie,
        patch('server.routes.auth.schedule_gitlab_repo_sync') as mock_gitlab_sync,
    ):
        # Act
        result = await keycloak_callback(
            code='test_code',
            state=_create_link_state(redirect_url, 'github'),
            kc_action_status='success',
            request=mock_request,
            background_tasks=mock_background_tasks,
            user_authorizer=create_mock_user_authorizer(),
        )

    # Assert
    assert isinstance(result, RedirectResponse)
    assert result.status_code == 302
    assert result.headers['location'] == redirect_url
    mock_token_manager.store_idp_tokens.assert_awaited_once_with(
        ProviderType.GITHUB, 'test_user_id', 'test_access_token'
    )
    mock_gitlab_sync.assert_called_once()
    cookie_kwargs = mock_set_cookie.call_args.kwargs
    assert cookie_kwargs['keycloak_access_token'] == 'test_access_token'
    assert cookie_kwargs['keycloak_refresh_token'] == 'test_refresh_token'
    assert cookie_kwargs['accepted_tos'] is True
    # Login side effects are skipped on the link-return leg
    mock_token_manager.validate_offline_token.assert_not_called()
    mock_background_tasks.add_task.assert_not_called()


@pytest.mark.asyncio
async def test_keycloak_callback_link_return_cancelled_reports_status(
    mock_request, mock_background_tasks, create_keycloak_user_info
):
    """A cancelled idp_link return stores nothing and reports the status."""
    # Arrange
    mock_token_manager, mock_user_store = _create_link_callback_mocks(
        create_keycloak_user_info
    )
    redirect_url = 'https://app.example.com/settings/integrations'

    with (
        patch('server.routes.auth.token_manager', mock_token_manager),
        patch('server.routes.auth.UserStore', mock_user_store),
        patch('server.routes.auth.set_response_cookie'),
        patch('server.routes.auth.schedule_gitlab_repo_sync') as mock_gitlab_sync,
    ):
        # Act
        result = await keycloak_callback(
            code='test_code',
            state=_create_link_state(redirect_url, 'github'),
            kc_action_status='cancelled',
            request=mock_request,
            background_tasks=mock_background_tasks,
            user_authorizer=create_mock_user_authorizer(),
        )

    # Assert
    assert result.status_code == 302
    assert result.headers['location'] == f'{redirect_url}?link_status=cancelled'
    mock_token_manager.store_idp_tokens.assert_not_called()
    mock_gitlab_sync.assert_not_called()


@pytest.mark.asyncio
async def test_keycloak_callback_link_return_reports_token_store_failure(
    mock_request, mock_background_tasks, create_keycloak_user_info
):
    """A broker token fetch failure redirects with an error instead of a 500."""
    # Arrange
    mock_token_manager, mock_user_store = _create_link_callback_mocks(
        create_keycloak_user_info
    )
    mock_token_manager.store_idp_tokens = AsyncMock(
        side_effect=RuntimeError('broker token unavailable')
    )
    redirect_url = 'https://app.example.com/settings/integrations'

    with (
        patch('server.routes.auth.token_manager', mock_token_manager),
        patch('server.routes.auth.UserStore', mock_user_store),
        patch('server.routes.auth.set_response_cookie'),
        patch('server.routes.auth.schedule_gitlab_repo_sync') as mock_gitlab_sync,
    ):
        # Act
        result = await keycloak_callback(
            code='test_code',
            state=_create_link_state(redirect_url, 'github'),
            kc_action_status='success',
            request=mock_request,
            background_tasks=mock_background_tasks,
            user_authorizer=create_mock_user_authorizer(),
        )

    # Assert
    assert result.status_code == 302
    assert result.headers['location'] == f'{redirect_url}?link_status=error'
    mock_gitlab_sync.assert_not_called()


@pytest.mark.asyncio
async def test_keycloak_callback_link_return_rejects_login_only_provider(
    mock_request, mock_background_tasks, create_keycloak_user_info
):
    """The login-only enterprise_sso IdP can't be linked as a git provider."""
    # Arrange
    mock_token_manager, mock_user_store = _create_link_callback_mocks(
        create_keycloak_user_info
    )

    with (
        patch('server.routes.auth.token_manager', mock_token_manager),
        patch('server.routes.auth.UserStore', mock_user_store),
        patch('server.routes.auth.set_response_cookie'),
    ):
        # Act / Assert
        with pytest.raises(HTTPException) as exc_info:
            await keycloak_callback(
                code='test_code',
                state=_create_link_state(
                    'https://app.example.com/settings/integrations',
                    'enterprise_sso',
                ),
                kc_action_status='success',
                request=mock_request,
                background_tasks=mock_background_tasks,
                user_authorizer=create_mock_user_authorizer(),
            )

    assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
    mock_token_manager.store_idp_tokens.assert_not_called()


AUDITED_USER_ID = '11111111-1111-1111-1111-111111111111'


@pytest.fixture
def audited_sign_in(mock_request, mock_background_tasks, create_keycloak_user_info):
    """A Keycloak sign-in that succeeds, with the audit log recorder replaced.

    The sign-in joins the user to no organization unless a test says so.
    """
    user = MagicMock(
        id=AUDITED_USER_ID, current_org_id='org', accepted_tos='2025-01-01'
    )
    with (
        patch('server.routes.auth.token_manager') as token_manager,
        patch('server.routes.auth.set_response_cookie'),
        patch('server.routes.auth.UserStore') as user_store,
        patch('server.routes.auth.get_analytics_service'),
        patch(
            'server.routes.auth._should_redirect_to_install',
            new=AsyncMock(return_value=False),
        ),
        patch('server.routes.auth.OrgInvitationService') as invitations,
        patch('server.routes.auth.DefaultOrgBootstrapService') as default_org,
        patch(
            'server.routes.auth.record_invitation_accepted', new_callable=AsyncMock
        ) as invitation_accepted,
        patch(
            'server.routes.auth.record_default_org_change', new_callable=AsyncMock
        ) as default_org_change,
        patch(
            'server.routes.auth.record_auth_event', new_callable=AsyncMock
        ) as signed_in,
        patch(
            'server.routes.auth.record_sign_in_refused', new_callable=AsyncMock
        ) as refused,
    ):
        user_store.get_user_by_id = AsyncMock(return_value=user)
        user_store.backfill_contact_name = AsyncMock()
        user_store.backfill_user_email = AsyncMock()
        user_store.grant_super_admin_if_listed = AsyncMock()
        user_store.record_login = AsyncMock()
        token_manager.get_keycloak_tokens = AsyncMock(
            return_value=('test_access_token', 'test_refresh_token')
        )
        token_manager.get_user_info = AsyncMock(
            return_value=create_keycloak_user_info(
                sub=AUDITED_USER_ID,
                preferred_username='test_user',
                identity_provider='github',
                email_verified=True,
            )
        )
        token_manager.get_idp_token_by_user_id = AsyncMock(
            return_value='stored_access_token'
        )
        token_manager.store_idp_tokens = AsyncMock()
        token_manager.validate_offline_token = AsyncMock(return_value=True)
        invitations.accept_pending_invitations_for_user = AsyncMock(return_value=[])
        default_org.apply_for_user = AsyncMock(
            return_value=(user, None, MembershipOutcome.UNCHANGED)
        )

        async def sign_in(authorizer=None, **state):
            state = {'redirect_url': 'https://example.com/', **state}
            return await keycloak_callback(
                code='test_code',
                state=base64.urlsafe_b64encode(json.dumps(state).encode()).decode(),
                request=mock_request,
                background_tasks=mock_background_tasks,
                user_authorizer=authorizer or create_mock_user_authorizer(),
            )

        yield SimpleNamespace(
            sign_in=sign_in,
            user=user,
            request=mock_request,
            token_manager=token_manager,
            user_store=user_store,
            invitations=invitations,
            default_org=default_org,
            invitation_accepted=invitation_accepted,
            default_org_change=default_org_change,
            signed_in=signed_in,
            refused=refused,
        )


@pytest.mark.asyncio
async def test_keycloak_callback_records_an_invitation_accepted_by_its_token(
    audited_sign_in,
):
    # Arrange
    invitation = MagicMock()
    audited_sign_in.invitations.accept_invitation = AsyncMock(return_value=invitation)

    # Act
    await audited_sign_in.sign_in(invitation_token='inv-test-token-123')

    # Assert
    audited_sign_in.invitation_accepted.assert_awaited_once_with(
        audited_sign_in.request,
        AUDITED_USER_ID,
        invitation,
        signing_in=audited_sign_in.user,
    )


@pytest.mark.asyncio
async def test_keycloak_callback_records_an_invitation_accepted_by_email_match(
    audited_sign_in,
):
    # Arrange
    invitation = MagicMock()
    audited_sign_in.invitations.accept_pending_invitations_for_user = AsyncMock(
        return_value=[invitation]
    )

    # Act
    await audited_sign_in.sign_in()

    # Assert
    audited_sign_in.invitation_accepted.assert_awaited_once_with(
        audited_sign_in.request,
        AUDITED_USER_ID,
        invitation,
        signing_in=audited_sign_in.user,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('outcome', 'created'),
    [(MembershipOutcome.ADDED, False), (MembershipOutcome.CREATED, True)],
)
async def test_keycloak_callback_records_joining_or_creating_the_default_org(
    audited_sign_in, outcome, created
):
    # Arrange
    org = MagicMock()
    audited_sign_in.default_org.apply_for_user = AsyncMock(
        return_value=(audited_sign_in.user, org, outcome)
    )

    # Act
    await audited_sign_in.sign_in()

    # Assert
    audited_sign_in.default_org_change.assert_awaited_once_with(
        audited_sign_in.request, audited_sign_in.user, org, created=created
    )


@pytest.mark.asyncio
async def test_keycloak_callback_records_nothing_when_no_membership_changes(
    audited_sign_in,
):
    # Act
    await audited_sign_in.sign_in()

    # Assert
    audited_sign_in.invitation_accepted.assert_not_awaited()
    audited_sign_in.default_org_change.assert_not_awaited()


@pytest.mark.asyncio
async def test_keycloak_callback_records_the_sign_in(audited_sign_in):
    # Act
    await audited_sign_in.sign_in()

    # Assert
    audited_sign_in.signed_in.assert_awaited_once_with(
        audited_sign_in.request,
        'auth.login.succeeded',
        audited_sign_in.user,
        signing_in=True,
        provider='github',
    )
    audited_sign_in.refused.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('role_check', 'authorizer', 'reason'),
    [
        (True, create_mock_user_authorizer(), 'missing_role'),
        (
            False,
            create_mock_user_authorizer(success=False, error_detail='blocked'),
            'blocked',
        ),
    ],
)
async def test_keycloak_callback_records_a_sign_in_refused_before_the_account_is_read(
    audited_sign_in, role_check, authorizer, reason
):
    # Arrange
    with patch('server.routes.auth.ROLE_CHECK_ENABLED', role_check):
        # Act
        with pytest.raises(HTTPException):
            await audited_sign_in.sign_in(authorizer=authorizer)

    # Assert: the account is named by its ID, for the recorder to look up.
    audited_sign_in.refused.assert_awaited_once_with(
        audited_sign_in.request,
        'github',
        reason,
        user_id=AUDITED_USER_ID,
        email=None,
    )
    audited_sign_in.signed_in.assert_not_awaited()


@pytest.mark.asyncio
async def test_keycloak_callback_records_a_new_user_past_the_license_limit(
    audited_sign_in,
):
    # Arrange
    audited_sign_in.user_store.get_user_by_id = AsyncMock(return_value=None)
    audited_sign_in.user_store.create_user = AsyncMock(
        side_effect=UserLimitReachedError(1)
    )

    # Act
    await audited_sign_in.sign_in()

    # Assert
    audited_sign_in.refused.assert_awaited_once_with(
        audited_sign_in.request, 'github', 'user_limit_reached', email=None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('recaptcha_token', [None, 'token'])
async def test_keycloak_callback_records_a_sign_in_blocked_by_recaptcha(
    audited_sign_in, recaptcha_token
):
    # Arrange: a missing token is refused, and so is a token that is assessed
    # as not allowed.
    with (
        patch('server.routes.auth.RECAPTCHA_SITE_KEY', 'test-site-key'),
        patch('server.routes.auth.recaptcha_service') as recaptcha,
    ):
        recaptcha.create_assessment.return_value = MagicMock(allowed=False)

        # Act
        await audited_sign_in.sign_in(recaptcha_token=recaptcha_token)

    # Assert
    audited_sign_in.refused.assert_awaited_once_with(
        audited_sign_in.request,
        'github',
        'recaptcha_blocked',
        user=audited_sign_in.user,
    )
    audited_sign_in.signed_in.assert_not_awaited()


@pytest.mark.asyncio
async def test_keycloak_callback_records_a_sign_in_held_for_email_verification(
    audited_sign_in, create_keycloak_user_info
):
    # Arrange
    audited_sign_in.token_manager.get_user_info.return_value = (
        create_keycloak_user_info(
            sub=AUDITED_USER_ID, identity_provider='github', email_verified=False
        )
    )
    with (
        patch('server.routes.email.verify_email', AsyncMock()),
        patch('server.routes.auth.check_rate_limit_by_user_id', AsyncMock()),
    ):
        # Act
        await audited_sign_in.sign_in()

    # Assert
    audited_sign_in.refused.assert_awaited_once_with(
        audited_sign_in.request,
        'github',
        'email_not_verified',
        user=audited_sign_in.user,
    )
    audited_sign_in.signed_in.assert_not_awaited()


@pytest.mark.asyncio
async def test_keycloak_callback_records_a_sign_in_refused_without_git_tokens(
    audited_sign_in,
):
    # Arrange: no provider tokens are stored, and Keycloak cannot supply them.
    audited_sign_in.token_manager.get_idp_token_by_user_id = AsyncMock(
        return_value=None
    )
    audited_sign_in.token_manager.store_idp_tokens = AsyncMock(
        side_effect=httpx.HTTPError('502 Bad Gateway')
    )
    audited_sign_in.token_manager.logout = AsyncMock()

    # Act
    await audited_sign_in.sign_in()

    # Assert
    audited_sign_in.refused.assert_awaited_once_with(
        audited_sign_in.request,
        'github',
        'git_provider_login_failed',
        user=audited_sign_in.user,
    )
    audited_sign_in.signed_in.assert_not_awaited()


@pytest.mark.asyncio
async def test_keycloak_callback_records_no_sign_in_for_a_git_provider_link(
    audited_sign_in,
):
    # Act: the return leg of linking a provider, for a user who is signed in.
    await audited_sign_in.sign_in(link_provider='github')

    # Assert
    audited_sign_in.signed_in.assert_not_awaited()
    audited_sign_in.refused.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('auth_type', 'signed_out'),
    [(AuthType.COOKIE, ['test_user_id']), (AuthType.BEARER, [])],
)
async def test_logout_records_a_sign_out_for_a_browser_session_only(
    auth_type, signed_out
):
    # Arrange
    mock_request = MagicMock()
    mock_request.state.user_auth = SaasUserAuth(
        refresh_token=SecretStr('refresh-token'),
        user_id='test_user_id',
        auth_type=auth_type,
    )
    with (
        patch('server.routes.auth.token_manager') as mock_token_manager,
        patch(
            'server.routes.auth.record_sign_out', new_callable=AsyncMock
        ) as mock_sign_out,
    ):
        mock_token_manager.logout = AsyncMock()

        # Act
        await logout(mock_request)

    # Assert
    assert [c.args for c in mock_sign_out.await_args_list] == [
        (mock_request, user_id) for user_id in signed_out
    ]
