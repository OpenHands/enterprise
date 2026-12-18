import hashlib
import hmac
import json
from contextlib import asynccontextmanager
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from integrations import utils as integration_utils
from server.auth.saas_user_auth import SaasUserAuth
from server.routes.integration.jira import (
    JiraLinkCreate,
    JiraWorkspaceCreate,
    _handle_workspace_link_creation,
    _resolve_jira_cloud_id,
    _validate_service_account,
    _validate_workspace_update_permissions,
    create_jira_workspace,
    create_workspace_link,
    get_current_workspace_link,
    get_jira_instance_status,
    jira_callback,
    jira_events,
    jira_integration_router,
    unlink_workspace,
    validate_workspace_integration,
    verify_jira_signature,
)


def create_httpx_mock(post_response=None, get_response=None, get_responses=None):
    """Create a mock for httpx.AsyncClient.

    Args:
        post_response: Response for POST requests. Can be a dict (JSON body) or
            a MagicMock for full control.
        get_response: Default response for GET requests. Can be a dict (JSON body) or
            a MagicMock for full control.
        get_responses: Dict of URL pattern -> response for conditional GET responses.
            e.g. {'accessible-resources': {...}, '/me': {...}}

    Returns:
        AsyncMock that can be used as httpx.AsyncClient context manager.
    """
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {'access_token': 'token'}

    if isinstance(post_response, dict):
        mock_post_response = MagicMock()
        mock_post_response.status_code = 200
        mock_post_response.json.return_value = post_response
    else:
        mock_post_response = post_response or mock_response

    # Create mock client with post/get methods
    mock_client = AsyncMock()
    mock_client.post = AsyncMock(return_value=mock_post_response)
    mock_client.get = AsyncMock(return_value=mock_response)

    # Set up conditional GET responses if provided
    if get_responses:

        async def mock_get(url, **kwargs):
            for pattern, resp in get_responses.items():
                if pattern in url:
                    mock_resp = MagicMock()
                    mock_resp.status_code = 200
                    mock_resp.json.return_value = resp
                    return mock_resp
            # Default response for unmatched URLs
            default_resp = MagicMock()
            default_resp.status_code = 404
            default_resp.json.return_value = {}
            return default_resp

        mock_client.get = AsyncMock(side_effect=mock_get)
    elif isinstance(get_response, dict):
        mock_get_response = MagicMock()
        mock_get_response.status_code = 200
        mock_get_response.json.return_value = get_response
        mock_client.get = AsyncMock(return_value=mock_get_response)

    # Create the AsyncClient context manager mock
    @asynccontextmanager
    async def mock_async_client():
        yield mock_client

    mock_httpx = AsyncMock()
    mock_httpx.__aenter__ = AsyncMock(return_value=mock_client)
    mock_httpx.__aexit__ = AsyncMock(return_value=None)
    return mock_httpx


@pytest.fixture
def mock_request():
    req = MagicMock(spec=Request)
    req.headers = {}
    req.cookies = {}
    req.app.state.redis = MagicMock()
    return req


@pytest.fixture
def mock_jira_manager():
    manager = MagicMock()
    manager.integration_store = AsyncMock()
    manager.validate_request = AsyncMock()
    return manager


@pytest.fixture
def mock_token_manager():
    return MagicMock()


@pytest.fixture
def mock_redis_client():
    client = MagicMock()
    client.exists.return_value = False
    client.setex.return_value = True
    return client


@pytest.fixture
def mock_user_auth():
    auth = AsyncMock(spec=SaasUserAuth)
    auth.get_user_id = AsyncMock(return_value='test_user_id')
    auth.get_user_email = AsyncMock(return_value='test@example.com')
    return auth


@pytest.mark.asyncio
@patch('server.routes.integration.jira.verify_jira_signature', new_callable=AsyncMock)
@patch('server.routes.integration.jira.redis_client', new_callable=MagicMock)
async def test_jira_events_invalid_signature(mock_redis, mock_verify, mock_request):
    with patch('server.routes.integration.jira.JIRA_WEBHOOKS_ENABLED', True):
        mock_request.body = AsyncMock(return_value=b'{}')
        mock_request.json = AsyncMock(return_value={})
        mock_verify.side_effect = HTTPException(
            status_code=403, detail="Request signatures didn't match!"
        )
        with pytest.raises(HTTPException) as exc_info:
            await jira_events(
                mock_request, MagicMock(), x_hub_signature='sha256=invalid'
            )
        assert exc_info.value.status_code == 403
        assert exc_info.value.detail == "Request signatures didn't match!"


@pytest.mark.asyncio
@patch('server.routes.integration.jira.verify_jira_signature', new_callable=AsyncMock)
@patch('server.routes.integration.jira.redis_client')
async def test_jira_events_duplicate_request(mock_redis, mock_verify, mock_request):
    with patch('server.routes.integration.jira.JIRA_WEBHOOKS_ENABLED', True):
        mock_request.body = AsyncMock(return_value=b'{}')
        mock_request.json = AsyncMock(return_value={})
        mock_verify.return_value = None
        mock_redis.exists.return_value = True
        response = await jira_events(
            mock_request, MagicMock(), x_hub_signature='sha256=sig123'
        )
        assert response.status_code == 200
        body = json.loads(response.body)
        assert body['success'] is True


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.redis_client')
async def test_create_jira_workspace_success(
    mock_redis, mock_get_auth, mock_request, mock_user_auth
):
    mock_get_auth.return_value = mock_user_auth
    mock_redis.setex.return_value = True
    workspace_data = JiraWorkspaceCreate(
        workspace_name='test-workspace',
        webhook_secret='secret',
        svc_acc_email='svc@test.com',
        svc_acc_api_key='key',
        is_active=True,
    )

    response = await create_jira_workspace(mock_request, workspace_data)
    content = json.loads(response.body)

    assert response.status_code == 200
    assert content['success'] is True
    assert content['redirect'] is True
    assert 'authorizationUrl' in content
    mock_redis.setex.assert_called_once()


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.redis_client')
async def test_create_workspace_link_success(
    mock_redis, mock_get_auth, mock_request, mock_user_auth
):
    mock_get_auth.return_value = mock_user_auth
    mock_redis.setex.return_value = True
    link_data = JiraLinkCreate(workspace_name='test-workspace')

    response = await create_workspace_link(mock_request, link_data)
    content = json.loads(response.body)

    assert response.status_code == 200
    assert content['success'] is True
    assert content['redirect'] is True
    assert 'authorizationUrl' in content
    mock_redis.setex.assert_called_once()


@pytest.mark.asyncio
@patch('server.routes.integration.jira.redis_client')
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
@patch(
    'server.routes.integration.jira._handle_workspace_link_creation',
    new_callable=AsyncMock,
)
async def test_jira_callback_workspace_integration_new_workspace(
    mock_handle_link, mock_manager, mock_redis, mock_request
):
    state = 'test_state'
    code = 'test_code'
    session_data = {
        'operation_type': 'workspace_integration',
        'keycloak_user_id': 'user1',
        'target_workspace': 'test.atlassian.net',
        'webhook_secret': 'secret',
        'svc_acc_email': 'email@test.com',
        'svc_acc_api_key': 'apikey',
        'is_active': True,
        'state': state,
    }
    mock_redis.get.return_value = json.dumps(session_data)

    # Set up httpx mock with conditional GET responses
    httpx_mock = create_httpx_mock(
        post_response={'access_token': 'token'},
        get_responses={
            'accessible-resources': [{'url': 'https://test.atlassian.net'}],
            '/me': {'account_id': 'jira_user_123'},
        },
    )

    mock_manager.integration_store.get_workspace_by_name.return_value = None

    with patch('server.routes.integration.jira.token_manager') as mock_token_manager:
        with patch('httpx.AsyncClient', return_value=httpx_mock):
            mock_token_manager.encrypt_text.side_effect = lambda x: f'enc_{x}'
            response = await jira_callback(mock_request, code, state)

            assert isinstance(response, RedirectResponse)
            assert response.status_code == status.HTTP_302_FOUND
            mock_manager.integration_store.create_workspace.assert_called_once()
            mock_handle_link.assert_called_once_with(
                'user1', 'jira_user_123', 'test.atlassian.net'
            )


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_get_current_workspace_link_found(
    mock_manager, mock_get_auth, mock_request, mock_user_auth
):
    mock_get_auth.return_value = mock_user_auth
    user_id = 'test_user_id'

    mock_user_created_at = datetime.now()
    mock_user_updated_at = datetime.now()
    mock_user = MagicMock(
        id=1,
        keycloak_user_id=user_id,
        jira_workspace_id=10,
        status='active',
    )
    mock_user.created_at = mock_user_created_at
    mock_user.updated_at = mock_user_updated_at

    mock_workspace_created_at = datetime.now()
    mock_workspace_updated_at = datetime.now()
    mock_workspace = MagicMock(
        id=10,
        status='active',
        admin_user_id=user_id,
        jira_cloud_id='test-cloud-id',
        svc_acc_email='service@test.com',
        svc_acc_api_key='encrypted-key',
    )
    mock_workspace.name = 'test-space'
    mock_workspace.created_at = mock_workspace_created_at
    mock_workspace.updated_at = mock_workspace_updated_at

    mock_manager.integration_store.get_user_by_active_workspace.return_value = mock_user
    mock_manager.integration_store.get_workspace_by_id.return_value = mock_workspace

    response = await get_current_workspace_link(mock_request)
    assert response.workspace.name == 'test-space'
    assert response.workspace.editable is True


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_get_current_workspace_link_returns_service_account_email_without_secrets(
    mock_manager, mock_get_auth, mock_request, mock_user_auth
):
    """The edit form pre-fills the non-secret email and reflects the stored
    status; the stored secrets are never returned to the browser."""
    mock_get_auth.return_value = mock_user_auth
    mock_user = MagicMock(
        id=1,
        keycloak_user_id='test_user_id',
        jira_workspace_id=10,
        status='active',
        created_at=datetime.now(),
        updated_at=datetime.now(),
    )
    mock_workspace = MagicMock(
        id=10,
        status='inactive',
        admin_user_id='test_user_id',
        jira_cloud_id='test-cloud-id',
        svc_acc_email='service@test.com',
        svc_acc_api_key='encrypted-key',
        webhook_secret='encrypted-secret',
        created_at=datetime.now(),
        updated_at=datetime.now(),
    )
    mock_workspace.name = 'test-space'
    mock_manager.integration_store.get_user_by_active_workspace.return_value = mock_user
    mock_manager.integration_store.get_workspace_by_id.return_value = mock_workspace

    response = await get_current_workspace_link(mock_request)

    assert response.workspace.svc_acc_email == 'service@test.com'
    assert response.workspace.status == 'inactive'
    payload = response.workspace.model_dump()
    assert 'svc_acc_api_key' not in payload
    assert 'webhook_secret' not in payload


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_unlink_workspace_admin(
    mock_manager, mock_get_auth, mock_request, mock_user_auth
):
    mock_get_auth.return_value = mock_user_auth
    user_id = 'test_user_id'
    mock_user = MagicMock(jira_workspace_id=10)
    mock_workspace = MagicMock(id=10, admin_user_id=user_id)
    mock_manager.integration_store.get_user_by_active_workspace.return_value = mock_user
    mock_manager.integration_store.get_workspace_by_id.return_value = mock_workspace

    response = await unlink_workspace(mock_request)
    content = json.loads(response.body)
    assert content['success'] is True
    mock_manager.integration_store.deactivate_workspace.assert_called_once_with(
        workspace_id=10
    )


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_validate_workspace_integration_success(
    mock_manager, mock_get_auth, mock_request, mock_user_auth
):
    mock_get_auth.return_value = mock_user_auth
    workspace_name = 'active-workspace'
    mock_workspace = MagicMock(status='active')
    mock_workspace.name = workspace_name
    mock_manager.integration_store.get_workspace_by_name.return_value = mock_workspace

    response = await validate_workspace_integration(mock_request, workspace_name)
    assert response.name == workspace_name
    assert response.status == 'active'
    assert response.message == 'Workspace integration is active'


# Additional comprehensive tests for better coverage


# Test Pydantic Model Validations
class TestJiraWorkspaceCreateValidation:
    def test_valid_workspace_create(self):
        data = JiraWorkspaceCreate(
            workspace_name='test-workspace',
            webhook_secret='secret123',
            svc_acc_email='test@example.com',
            svc_acc_api_key='api_key_123',
            is_active=True,
        )
        assert data.workspace_name == 'test-workspace'
        assert data.svc_acc_email == 'test@example.com'

    def test_invalid_workspace_name(self):
        with pytest.raises(ValidationError) as exc_info:
            JiraWorkspaceCreate(
                workspace_name='test workspace!',  # Contains space and special char
                webhook_secret='secret123',
                svc_acc_email='test@example.com',
                svc_acc_api_key='api_key_123',
            )
        assert 'workspace_name can only contain alphanumeric characters' in str(
            exc_info.value
        )

    def test_invalid_email(self):
        with pytest.raises(ValidationError) as exc_info:
            JiraWorkspaceCreate(
                workspace_name='test-workspace',
                webhook_secret='secret123',
                svc_acc_email='invalid-email',
                svc_acc_api_key='api_key_123',
            )
        assert 'svc_acc_email must be a valid email address' in str(exc_info.value)

    def test_webhook_secret_with_spaces(self):
        with pytest.raises(ValidationError) as exc_info:
            JiraWorkspaceCreate(
                workspace_name='test-workspace',
                webhook_secret='secret with spaces',
                svc_acc_email='test@example.com',
                svc_acc_api_key='api_key_123',
            )
        assert 'webhook_secret cannot contain spaces' in str(exc_info.value)

    def test_api_key_with_spaces(self):
        with pytest.raises(ValidationError) as exc_info:
            JiraWorkspaceCreate(
                workspace_name='test-workspace',
                webhook_secret='secret123',
                svc_acc_email='test@example.com',
                svc_acc_api_key='api key with spaces',
            )
        assert 'svc_acc_api_key cannot contain spaces' in str(exc_info.value)


class TestJiraLinkCreateValidation:
    def test_valid_link_create(self):
        data = JiraLinkCreate(workspace_name='test-workspace')
        assert data.workspace_name == 'test-workspace'

    def test_invalid_workspace_name(self):
        with pytest.raises(ValidationError) as exc_info:
            JiraLinkCreate(workspace_name='invalid workspace!')
        assert 'workspace can only contain alphanumeric characters' in str(
            exc_info.value
        )


# Test jira_events error scenarios
@pytest.mark.asyncio
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
@patch('server.routes.integration.jira.verify_jira_signature', new_callable=AsyncMock)
@patch('server.routes.integration.jira.redis_client', new_callable=MagicMock)
async def test_jira_events_processing_success(
    mock_redis, mock_verify, mock_manager, mock_request
):
    with patch('server.routes.integration.jira.JIRA_WEBHOOKS_ENABLED', True):
        mock_request.body = AsyncMock(return_value=b'{"test": "payload"}')
        mock_request.json = AsyncMock(return_value={'test': 'payload'})
        mock_verify.return_value = None
        mock_redis.exists.return_value = False

        background_tasks = MagicMock()
        response = await jira_events(
            mock_request, background_tasks, x_hub_signature='sha256=sig123'
        )

        assert response.status_code == 200
        body = json.loads(response.body)
        assert body['success'] is True
        mock_redis.setex.assert_called_once_with('jira:sig123', 300, '1')
        background_tasks.add_task.assert_called_once()


@pytest.mark.asyncio
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
@patch('server.routes.integration.jira.verify_jira_signature', new_callable=AsyncMock)
@patch('server.routes.integration.jira.redis_client', new_callable=MagicMock)
async def test_jira_events_use_the_resolver_label_saved_before_them(
    mock_redis, mock_verify, mock_manager, monkeypatch
):
    # Arrange
    monkeypatch.setattr(integration_utils, '_oh_label', 'openhands')
    monkeypatch.setattr(integration_utils, '_oh_label_loaded_at', None)
    mock_redis.exists.return_value = False
    app = FastAPI()
    app.include_router(jira_integration_router)

    with (
        patch('server.routes.integration.jira.JIRA_WEBHOOKS_ENABLED', True),
        patch(
            'storage.instance_settings_store.InstanceSettingsStore.get_resolver_label',
            AsyncMock(return_value='oh-agent'),
        ),
    ):
        # Act
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url='http://test'
        ) as client:
            response = await client.post(
                '/integration/jira/events',
                json={'webhookEvent': 'comment_created'},
                headers={'x-hub-signature': 'sha256=sig123'},
            )

    # Assert
    assert response.status_code == 200
    assert integration_utils.get_oh_labels() == ('oh-agent', '@oh-agent')


@pytest.mark.asyncio
@patch('server.routes.integration.jira.verify_jira_signature', new_callable=AsyncMock)
@patch('server.routes.integration.jira.redis_client', new_callable=MagicMock)
async def test_jira_events_general_exception(mock_redis, mock_verify, mock_request):
    with patch('server.routes.integration.jira.JIRA_WEBHOOKS_ENABLED', True):
        mock_request.body = AsyncMock(side_effect=Exception('Unexpected error'))
        mock_request.json = AsyncMock(return_value={})

        response = await jira_events(
            mock_request, MagicMock(), x_hub_signature='sha256=sig123'
        )

        assert response.status_code == 500
        body = json.loads(response.body)
        assert 'Internal server error processing webhook' in body['error']


@pytest.mark.asyncio
@patch('server.routes.integration.jira.logger')
@patch('server.routes.integration.jira.verify_jira_signature', new_callable=AsyncMock)
@patch('server.routes.integration.jira.redis_client', new_callable=MagicMock)
async def test_jira_events_invalid_json_body(
    mock_redis, mock_verify, mock_logger, mock_request
):
    """A non-JSON body should be logged with its preview and return 400."""
    with patch('server.routes.integration.jira.JIRA_WEBHOOKS_ENABLED', True):
        bad_body = b'<html>some proxy error page</html>'
        mock_request.body = AsyncMock(return_value=bad_body)
        mock_request.json = AsyncMock(
            side_effect=json.JSONDecodeError('Expecting value', '', 0)
        )
        mock_request.headers = {'content-type': 'text/html'}

        with pytest.raises(HTTPException) as exc_info:
            await jira_events(
                mock_request, MagicMock(), x_hub_signature='sha256=sig123'
            )

        assert exc_info.value.status_code == 400
        assert 'not valid JSON' in exc_info.value.detail
        mock_logger.error.assert_called_once()
        log_kwargs = mock_logger.error.call_args.kwargs
        assert log_kwargs['extra']['body_preview'] == bad_body.decode('utf-8')
        assert log_kwargs['extra']['body_length'] == len(bad_body)
        assert log_kwargs['extra']['content_type'] == 'text/html'
        # Signature verification must NOT have been reached
        mock_verify.assert_not_called()


# Test verify_jira_signature
class TestVerifyJiraSignature:
    """Test Jira webhook signature verification."""

    @pytest.fixture
    def sample_payload(self):
        """Sample webhook payload with comment_created event."""
        return {
            'webhookEvent': 'comment_created',
            'comment': {
                'body': 'Test comment @openhands',
                'author': {
                    'emailAddress': 'user@test.com',
                    'displayName': 'Test User',
                    'self': 'https://test.atlassian.net/rest/api/2/user?accountId=123',
                },
            },
            'issue': {
                'id': '12345',
                'key': 'TEST-123',
                'self': 'https://test.atlassian.net/rest/api/2/issue/12345',
            },
        }

    @pytest.fixture
    def mock_workspace(self):
        """Create a mock workspace."""
        workspace = MagicMock()
        workspace.id = 1
        workspace.name = 'test.atlassian.net'
        workspace.status = 'active'
        workspace.webhook_secret = 'encrypted_secret'
        return workspace

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'signature,expected_detail',
        [
            (None, 'x-hub-signature header is missing!'),
            ('', 'x-hub-signature header is missing!'),
        ],
        ids=['signature_none', 'signature_empty'],
    )
    async def test_missing_signature(self, signature, expected_detail, sample_payload):
        """Test that missing or empty signature raises HTTPException."""
        body = json.dumps(sample_payload).encode()

        with pytest.raises(HTTPException) as exc_info:
            await verify_jira_signature(body, signature, sample_payload)

        assert exc_info.value.status_code == 403
        assert exc_info.value.detail == expected_detail

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'payload',
        [
            {'webhookEvent': 'unknown_event'},
            {'webhookEvent': 'comment_created', 'comment': {}},
            {'webhookEvent': 'comment_created', 'comment': {'author': {}}},
            {'webhookEvent': 'jira:issue_updated', 'user': {}},
            {},
        ],
        ids=[
            'unknown_event',
            'missing_author',
            'missing_self_url',
            'issue_updated_missing_self',
            'empty_payload',
        ],
    )
    @patch('server.routes.integration.jira.jira_manager')
    async def test_workspace_name_not_found(self, mock_manager, payload):
        """Test that missing workspace name in payload raises HTTPException."""
        mock_manager.get_workspace_name_from_payload.return_value = None
        body = json.dumps(payload).encode()

        with pytest.raises(HTTPException) as exc_info:
            await verify_jira_signature(body, 'valid_signature', payload)

        assert exc_info.value.status_code == 403
        assert exc_info.value.detail == 'Workspace name not found in payload'

    @pytest.mark.asyncio
    @patch('server.routes.integration.jira.jira_manager')
    async def test_workspace_not_found_in_database(self, mock_manager, sample_payload):
        """Test that workspace not found in database raises HTTPException."""
        mock_manager.get_workspace_name_from_payload.return_value = 'test.atlassian.net'
        mock_manager.integration_store.get_workspace_by_name = AsyncMock(
            return_value=None
        )
        body = json.dumps(sample_payload).encode()

        with pytest.raises(HTTPException) as exc_info:
            await verify_jira_signature(body, 'valid_signature', sample_payload)

        assert exc_info.value.status_code == 403
        assert exc_info.value.detail == 'Unidentified workspace'

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'workspace_status',
        ['inactive', 'disabled', 'pending'],
        ids=['inactive', 'disabled', 'pending'],
    )
    @patch('server.routes.integration.jira.jira_manager')
    async def test_workspace_not_active(
        self, mock_manager, workspace_status, sample_payload, mock_workspace
    ):
        """Test that inactive workspace raises HTTPException."""
        mock_workspace.status = workspace_status
        mock_manager.get_workspace_name_from_payload.return_value = 'test.atlassian.net'
        mock_manager.integration_store.get_workspace_by_name = AsyncMock(
            return_value=mock_workspace
        )
        body = json.dumps(sample_payload).encode()

        with pytest.raises(HTTPException) as exc_info:
            await verify_jira_signature(body, 'valid_signature', sample_payload)

        assert exc_info.value.status_code == 403
        assert exc_info.value.detail == 'Workspace is inactive'

    @pytest.mark.asyncio
    @patch('server.routes.integration.jira.token_manager')
    @patch('server.routes.integration.jira.jira_manager')
    async def test_signature_mismatch(
        self, mock_manager, mock_token_mgr, sample_payload, mock_workspace
    ):
        """Test that signature mismatch raises HTTPException."""
        mock_manager.get_workspace_name_from_payload.return_value = 'test.atlassian.net'
        mock_manager.integration_store.get_workspace_by_name = AsyncMock(
            return_value=mock_workspace
        )
        mock_token_mgr.decrypt_text.return_value = 'webhook_secret'
        body = json.dumps(sample_payload).encode()

        with pytest.raises(HTTPException) as exc_info:
            await verify_jira_signature(body, 'invalid_signature', sample_payload)

        assert exc_info.value.status_code == 403
        assert exc_info.value.detail == "Request signatures didn't match!"

    @pytest.mark.asyncio
    @patch('server.routes.integration.jira.token_manager')
    @patch('server.routes.integration.jira.jira_manager')
    async def test_valid_signature(
        self, mock_manager, mock_token_mgr, sample_payload, mock_workspace
    ):
        """Test that valid signature passes verification."""
        webhook_secret = 'webhook_secret'
        mock_manager.get_workspace_name_from_payload.return_value = 'test.atlassian.net'
        mock_manager.integration_store.get_workspace_by_name = AsyncMock(
            return_value=mock_workspace
        )
        mock_token_mgr.decrypt_text.return_value = webhook_secret

        body = json.dumps(sample_payload).encode()
        valid_signature = hmac.new(
            webhook_secret.encode(), body, hashlib.sha256
        ).hexdigest()

        # Should not raise any exception
        result = await verify_jira_signature(body, valid_signature, sample_payload)
        assert result is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'event_type,payload_key,author_key',
        [
            ('comment_created', 'comment', 'author'),
            ('jira:issue_updated', 'user', None),
        ],
        ids=['comment_created', 'issue_updated'],
    )
    @patch('server.routes.integration.jira.token_manager')
    @patch('server.routes.integration.jira.jira_manager')
    async def test_valid_signature_different_events(
        self,
        mock_manager,
        mock_token_mgr,
        event_type,
        payload_key,
        author_key,
        mock_workspace,
    ):
        """Test valid signature verification for different webhook events."""
        webhook_secret = 'webhook_secret'
        mock_manager.get_workspace_name_from_payload.return_value = 'test.atlassian.net'
        mock_manager.integration_store.get_workspace_by_name = AsyncMock(
            return_value=mock_workspace
        )
        mock_token_mgr.decrypt_text.return_value = webhook_secret

        if event_type == 'comment_created':
            payload = {
                'webhookEvent': event_type,
                'comment': {
                    'body': 'Test',
                    'author': {
                        'self': 'https://test.atlassian.net/rest/api/2/user?id=1'
                    },
                },
            }
        else:
            payload = {
                'webhookEvent': event_type,
                'user': {'self': 'https://test.atlassian.net/rest/api/2/user?id=1'},
            }

        body = json.dumps(payload).encode()
        valid_signature = hmac.new(
            webhook_secret.encode(), body, hashlib.sha256
        ).hexdigest()

        result = await verify_jira_signature(body, valid_signature, payload)
        assert result is None


# Test create_jira_workspace error scenarios
@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
async def test_create_jira_workspace_auth_failure(mock_get_auth, mock_request):
    mock_get_auth.side_effect = HTTPException(status_code=401, detail='Unauthorized')

    workspace_data = JiraWorkspaceCreate(
        workspace_name='test-workspace',
        webhook_secret='secret',
        svc_acc_email='svc@test.com',
        svc_acc_api_key='key',
    )

    with pytest.raises(HTTPException) as exc_info:
        await create_jira_workspace(mock_request, workspace_data)
    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.redis_client')
async def test_create_jira_workspace_redis_failure(
    mock_redis, mock_get_auth, mock_request, mock_user_auth
):
    mock_get_auth.return_value = mock_user_auth
    mock_redis.setex.return_value = False  # Redis operation failed

    workspace_data = JiraWorkspaceCreate(
        workspace_name='test-workspace',
        webhook_secret='secret',
        svc_acc_email='svc@test.com',
        svc_acc_api_key='key',
    )

    with pytest.raises(HTTPException) as exc_info:
        await create_jira_workspace(mock_request, workspace_data)
    assert exc_info.value.status_code == 500
    assert 'Failed to create integration session' in exc_info.value.detail


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
async def test_create_jira_workspace_unexpected_error(mock_get_auth, mock_request):
    mock_get_auth.side_effect = Exception('Unexpected error')

    workspace_data = JiraWorkspaceCreate(
        workspace_name='test-workspace',
        webhook_secret='secret',
        svc_acc_email='svc@test.com',
        svc_acc_api_key='key',
    )

    with pytest.raises(HTTPException) as exc_info:
        await create_jira_workspace(mock_request, workspace_data)
    assert exc_info.value.status_code == 500
    assert 'Failed to create workspace' in exc_info.value.detail


# Test create_workspace_link error scenarios
@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.redis_client')
async def test_create_workspace_link_redis_failure(
    mock_redis, mock_get_auth, mock_request, mock_user_auth
):
    mock_get_auth.return_value = mock_user_auth
    mock_redis.setex.return_value = False

    link_data = JiraLinkCreate(workspace_name='test-workspace')

    with pytest.raises(HTTPException) as exc_info:
        await create_workspace_link(mock_request, link_data)
    assert exc_info.value.status_code == 500
    assert 'Failed to create integration session' in exc_info.value.detail


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
async def test_create_workspace_link_unexpected_error(mock_get_auth, mock_request):
    mock_get_auth.side_effect = Exception('Unexpected error')

    link_data = JiraLinkCreate(workspace_name='test-workspace')

    with pytest.raises(HTTPException) as exc_info:
        await create_workspace_link(mock_request, link_data)
    assert exc_info.value.status_code == 500
    assert 'Failed to register user' in exc_info.value.detail


# Test jira_callback error scenarios
@pytest.mark.asyncio
@patch('server.routes.integration.jira.redis_client')
async def test_jira_callback_no_session(mock_redis, mock_request):
    mock_redis.get.return_value = None

    with pytest.raises(HTTPException) as exc_info:
        await jira_callback(mock_request, 'code', 'state')
    assert exc_info.value.status_code == 400
    assert 'No active integration session found' in exc_info.value.detail


@pytest.mark.asyncio
@patch('server.routes.integration.jira.redis_client')
async def test_jira_callback_state_mismatch(mock_redis, mock_request):
    session_data = {'state': 'different_state'}
    mock_redis.get.return_value = json.dumps(session_data)

    with pytest.raises(HTTPException) as exc_info:
        await jira_callback(mock_request, 'code', 'wrong_state')
    assert exc_info.value.status_code == 400
    assert 'State mismatch. Possible CSRF attack' in exc_info.value.detail


@pytest.mark.asyncio
@patch('server.routes.integration.jira.redis_client')
async def test_jira_callback_token_fetch_failure(mock_redis, mock_request):
    session_data = {'state': 'test_state'}
    mock_redis.get.return_value = json.dumps(session_data)

    # Create httpx mock with failing POST response
    mock_post_response = MagicMock()
    mock_post_response.status_code = 400
    mock_post_response.text = 'Token error'

    mock_client = AsyncMock()
    mock_client.post = AsyncMock(return_value=mock_post_response)

    mock_httpx = AsyncMock()
    mock_httpx.__aenter__ = AsyncMock(return_value=mock_client)
    mock_httpx.__aexit__ = AsyncMock(return_value=None)

    with patch('httpx.AsyncClient', return_value=mock_httpx):
        with pytest.raises(HTTPException) as exc_info:
            await jira_callback(mock_request, 'code', 'test_state')
        assert exc_info.value.status_code == 400
        assert 'Error fetching token' in exc_info.value.detail


@pytest.mark.asyncio
@patch('server.routes.integration.jira.redis_client')
async def test_jira_callback_resources_fetch_failure(mock_redis, mock_request):
    session_data = {'state': 'test_state'}
    mock_redis.get.return_value = json.dumps(session_data)

    # Create httpx mock with successful POST but failing GET
    mock_post_response = MagicMock()
    mock_post_response.status_code = 200
    mock_post_response.json.return_value = {'access_token': 'token'}

    mock_get_response = MagicMock()
    mock_get_response.status_code = 400
    mock_get_response.text = 'Resources error'

    mock_client = AsyncMock()
    mock_client.post = AsyncMock(return_value=mock_post_response)
    mock_client.get = AsyncMock(return_value=mock_get_response)

    mock_httpx = AsyncMock()
    mock_httpx.__aenter__ = AsyncMock(return_value=mock_client)
    mock_httpx.__aexit__ = AsyncMock(return_value=None)

    with patch('httpx.AsyncClient', return_value=mock_httpx):
        with pytest.raises(HTTPException) as exc_info:
            await jira_callback(mock_request, 'code', 'test_state')
        assert exc_info.value.status_code == 400
        assert 'Error fetching resources' in exc_info.value.detail


@pytest.mark.asyncio
@patch('server.routes.integration.jira.redis_client')
async def test_jira_callback_unauthorized_workspace(mock_redis, mock_request):
    session_data = {'state': 'test_state', 'target_workspace': 'target.atlassian.net'}
    mock_redis.get.return_value = json.dumps(session_data)

    # Create httpx mock with different URL for accessible-resources
    mock_post_response = MagicMock()
    mock_post_response.status_code = 200
    mock_post_response.json.return_value = {'access_token': 'token'}

    mock_get_response = MagicMock()
    mock_get_response.status_code = 200
    mock_get_response.json.return_value = [{'url': 'https://different.atlassian.net'}]

    mock_client = AsyncMock()
    mock_client.post = AsyncMock(return_value=mock_post_response)
    mock_client.get = AsyncMock(return_value=mock_get_response)

    mock_httpx = AsyncMock()
    mock_httpx.__aenter__ = AsyncMock(return_value=mock_client)
    mock_httpx.__aexit__ = AsyncMock(return_value=None)

    with patch('httpx.AsyncClient', return_value=mock_httpx):
        with pytest.raises(HTTPException) as exc_info:
            await jira_callback(mock_request, 'code', 'test_state')
        assert exc_info.value.status_code == 401
        assert 'User is not authorized to access workspace' in exc_info.value.detail


@pytest.mark.asyncio
@patch('server.routes.integration.jira.redis_client')
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
@patch(
    'server.routes.integration.jira._handle_workspace_link_creation',
    new_callable=AsyncMock,
)
async def test_jira_callback_workspace_integration_existing_workspace(
    mock_handle_link, mock_manager, mock_redis, mock_request
):
    state = 'test_state'
    session_data = {
        'operation_type': 'workspace_integration',
        'keycloak_user_id': 'user1',
        'target_workspace': 'existing.atlassian.net',
        'webhook_secret': 'secret',
        'svc_acc_email': 'email@test.com',
        'svc_acc_api_key': 'apikey',
        'is_active': True,
        'state': state,
    }
    mock_redis.get.return_value = json.dumps(session_data)

    # Set up httpx mock with conditional GET responses
    httpx_mock = create_httpx_mock(
        post_response={'access_token': 'token'},
        get_responses={
            'accessible-resources': [{'url': 'https://existing.atlassian.net'}],
            '/me': {'account_id': 'jira_user_123'},
        },
    )

    # Mock existing workspace
    mock_workspace = MagicMock(id=1)
    mock_manager.integration_store.get_workspace_by_name.return_value = mock_workspace

    with patch('server.routes.integration.jira.token_manager') as mock_token_manager:
        with patch('httpx.AsyncClient', return_value=httpx_mock):
            with patch(
                'server.routes.integration.jira._validate_workspace_update_permissions'
            ) as mock_validate:
                mock_validate.return_value = mock_workspace
                mock_token_manager.encrypt_text.side_effect = lambda x: f'enc_{x}'

                response = await jira_callback(mock_request, 'code', state)

                assert isinstance(response, RedirectResponse)
                assert response.status_code == status.HTTP_302_FOUND
                mock_manager.integration_store.update_workspace.assert_called_once()
                mock_handle_link.assert_called_once_with(
                    'user1', 'jira_user_123', 'existing.atlassian.net'
                )


@pytest.mark.asyncio
@patch('server.routes.integration.jira.redis_client')
async def test_jira_callback_invalid_operation_type(mock_redis, mock_request):
    session_data = {
        'operation_type': 'invalid_operation',
        'target_workspace': 'test.atlassian.net',
        'keycloak_user_id': 'user1',
        'state': 'test_state',
    }
    mock_redis.get.return_value = json.dumps(session_data)

    # Set up httpx mock (though it won't be called due to invalid operation type check)
    httpx_mock = create_httpx_mock(
        post_response={'access_token': 'token'},
        get_responses={
            'accessible-resources': [{'url': 'https://test.atlassian.net'}],
            '/me': {'account_id': 'jira_user_123'},
        },
    )

    with patch('httpx.AsyncClient', return_value=httpx_mock):
        with pytest.raises(HTTPException) as exc_info:
            await jira_callback(mock_request, 'code', 'test_state')
        assert exc_info.value.status_code == 400
        assert 'Invalid operation type' in exc_info.value.detail


# Test get_current_workspace_link error scenarios
@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_get_current_workspace_link_user_not_found(
    mock_manager, mock_get_auth, mock_request, mock_user_auth
):
    mock_get_auth.return_value = mock_user_auth
    mock_manager.integration_store.get_user_by_active_workspace.return_value = None

    with pytest.raises(HTTPException) as exc_info:
        await get_current_workspace_link(mock_request)
    assert exc_info.value.status_code == 404
    assert 'User is not registered for Jira integration' in exc_info.value.detail


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_get_current_workspace_link_workspace_not_found(
    mock_manager, mock_get_auth, mock_request, mock_user_auth
):
    mock_get_auth.return_value = mock_user_auth
    mock_user = MagicMock(jira_workspace_id=10)
    mock_manager.integration_store.get_user_by_active_workspace.return_value = mock_user
    mock_manager.integration_store.get_workspace_by_id.return_value = None

    with pytest.raises(HTTPException) as exc_info:
        await get_current_workspace_link(mock_request)
    assert exc_info.value.status_code == 404
    assert 'Workspace not found for the user' in exc_info.value.detail


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_get_current_workspace_link_not_editable(
    mock_manager, mock_get_auth, mock_request, mock_user_auth
):
    mock_get_auth.return_value = mock_user_auth
    user_id = 'test_user_id'
    different_admin = 'different_admin'

    mock_user = MagicMock(
        id=1,
        keycloak_user_id=user_id,
        jira_workspace_id=10,
        status='active',
        created_at=datetime.now(),
        updated_at=datetime.now(),
    )

    mock_workspace = MagicMock(
        id=10,
        status='active',
        admin_user_id=different_admin,
        created_at=datetime.now(),
        updated_at=datetime.now(),
        jira_cloud_id='test-cloud-id',
        svc_acc_email='service@test.com',
        svc_acc_api_key='encrypted-key',
    )
    # Fix the name attribute to be a string instead of MagicMock
    mock_workspace.name = 'test-space'

    mock_manager.integration_store.get_user_by_active_workspace.return_value = mock_user
    mock_manager.integration_store.get_workspace_by_id.return_value = mock_workspace

    response = await get_current_workspace_link(mock_request)
    assert response.workspace.editable is False


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_get_current_workspace_link_unexpected_error(
    mock_manager, mock_get_auth, mock_request, mock_user_auth
):
    mock_get_auth.return_value = mock_user_auth
    mock_manager.integration_store.get_user_by_active_workspace.side_effect = Exception(
        'DB error'
    )

    with pytest.raises(HTTPException) as exc_info:
        await get_current_workspace_link(mock_request)
    assert exc_info.value.status_code == 500
    assert 'Failed to retrieve user' in exc_info.value.detail


# Test unlink_workspace error scenarios
@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_unlink_workspace_user_not_found(
    mock_manager, mock_get_auth, mock_request, mock_user_auth
):
    mock_get_auth.return_value = mock_user_auth
    mock_manager.integration_store.get_user_by_active_workspace.return_value = None

    with pytest.raises(HTTPException) as exc_info:
        await unlink_workspace(mock_request)
    assert exc_info.value.status_code == 404
    assert 'User is not registered for Jira integration' in exc_info.value.detail


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_unlink_workspace_workspace_not_found(
    mock_manager, mock_get_auth, mock_request, mock_user_auth
):
    mock_get_auth.return_value = mock_user_auth
    mock_user = MagicMock(jira_workspace_id=10)
    mock_manager.integration_store.get_user_by_active_workspace.return_value = mock_user
    mock_manager.integration_store.get_workspace_by_id.return_value = None

    with pytest.raises(HTTPException) as exc_info:
        await unlink_workspace(mock_request)
    assert exc_info.value.status_code == 404
    assert 'Workspace not found for the user' in exc_info.value.detail


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_unlink_workspace_non_admin(
    mock_manager, mock_get_auth, mock_request, mock_user_auth
):
    mock_get_auth.return_value = mock_user_auth
    user_id = 'test_user_id'
    mock_user = MagicMock(jira_workspace_id=10)
    mock_workspace = MagicMock(id=10, admin_user_id='different_admin')
    mock_manager.integration_store.get_user_by_active_workspace.return_value = mock_user
    mock_manager.integration_store.get_workspace_by_id.return_value = mock_workspace

    response = await unlink_workspace(mock_request)
    content = json.loads(response.body)
    assert content['success'] is True
    mock_manager.integration_store.update_user_integration_status.assert_called_once_with(
        user_id, 'inactive'
    )


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_unlink_workspace_unexpected_error(
    mock_manager, mock_get_auth, mock_request, mock_user_auth
):
    mock_get_auth.return_value = mock_user_auth
    mock_manager.integration_store.get_user_by_active_workspace.side_effect = Exception(
        'DB error'
    )

    with pytest.raises(HTTPException) as exc_info:
        await unlink_workspace(mock_request)
    assert exc_info.value.status_code == 500
    assert 'Failed to unlink user' in exc_info.value.detail


# Test validate_workspace_integration error scenarios
@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
async def test_validate_workspace_integration_invalid_name(
    mock_get_auth, mock_request, mock_user_auth
):
    mock_get_auth.return_value = mock_user_auth

    with pytest.raises(HTTPException) as exc_info:
        await validate_workspace_integration(mock_request, 'invalid workspace!')
    assert exc_info.value.status_code == 400
    assert (
        'workspace_name can only contain alphanumeric characters'
        in exc_info.value.detail
    )


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
async def test_validate_workspace_integration_no_email(
    mock_get_auth, mock_request, mock_user_auth
):
    mock_user_auth.get_user_email.return_value = None
    mock_get_auth.return_value = mock_user_auth

    with pytest.raises(HTTPException) as exc_info:
        await validate_workspace_integration(mock_request, 'test-workspace')
    assert exc_info.value.status_code == 400
    assert 'Unable to retrieve user email' in exc_info.value.detail


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_validate_workspace_integration_workspace_not_found(
    mock_manager, mock_get_auth, mock_request, mock_user_auth
):
    mock_get_auth.return_value = mock_user_auth
    mock_manager.integration_store.get_workspace_by_name.return_value = None

    with pytest.raises(HTTPException) as exc_info:
        await validate_workspace_integration(mock_request, 'nonexistent-workspace')
    assert exc_info.value.status_code == 404
    assert (
        "Workspace with name 'nonexistent-workspace' not found" in exc_info.value.detail
    )


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_validate_workspace_integration_inactive_workspace(
    mock_manager, mock_get_auth, mock_request, mock_user_auth
):
    mock_get_auth.return_value = mock_user_auth
    mock_workspace = MagicMock(status='inactive')
    # Fix the name attribute to be a string instead of MagicMock
    mock_workspace.name = 'test-workspace'
    mock_manager.integration_store.get_workspace_by_name.return_value = mock_workspace

    with pytest.raises(HTTPException) as exc_info:
        await validate_workspace_integration(mock_request, 'test-workspace')
    assert exc_info.value.status_code == 404
    assert "Workspace 'test-workspace' is not active" in exc_info.value.detail


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_validate_workspace_integration_unexpected_error(
    mock_manager, mock_get_auth, mock_request, mock_user_auth
):
    mock_get_auth.return_value = mock_user_auth
    mock_manager.integration_store.get_workspace_by_name.side_effect = Exception(
        'DB error'
    )

    with pytest.raises(HTTPException) as exc_info:
        await validate_workspace_integration(mock_request, 'test-workspace')
    assert exc_info.value.status_code == 500
    assert 'Failed to validate organization' in exc_info.value.detail


# Test helper functions
@pytest.mark.asyncio
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_handle_workspace_link_creation_workspace_not_found(mock_manager):
    mock_manager.integration_store.get_workspace_by_name.return_value = None

    with pytest.raises(HTTPException) as exc_info:
        await _handle_workspace_link_creation(
            'user1', 'jira_user_123', 'nonexistent-workspace'
        )
    assert exc_info.value.status_code == 404
    assert 'Workspace "nonexistent-workspace" not found' in exc_info.value.detail


@pytest.mark.asyncio
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_handle_workspace_link_creation_inactive_workspace(mock_manager):
    mock_workspace = MagicMock(status='inactive')
    mock_manager.integration_store.get_workspace_by_name.return_value = mock_workspace
    mock_manager.integration_store.get_user_by_active_workspace.return_value = None

    with pytest.raises(HTTPException) as exc_info:
        await _handle_workspace_link_creation(
            'user1', 'jira_user_123', 'inactive-workspace'
        )
    assert exc_info.value.status_code == 400
    assert 'Workspace "inactive-workspace" is not active' in exc_info.value.detail


@pytest.mark.asyncio
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_handle_workspace_link_creation_already_linked_same_workspace(
    mock_manager,
):
    mock_workspace = MagicMock(id=1, status='active')
    mock_existing_user = MagicMock(jira_workspace_id=1)

    mock_manager.integration_store.get_workspace_by_name.return_value = mock_workspace
    mock_manager.integration_store.get_user_by_active_workspace.return_value = (
        mock_existing_user
    )

    # Should not raise exception and should not create new link
    await _handle_workspace_link_creation('user1', 'jira_user_123', 'test-workspace')

    mock_manager.integration_store.create_workspace_link.assert_not_called()
    mock_manager.integration_store.update_user_integration_status.assert_not_called()


@pytest.mark.asyncio
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_handle_workspace_link_creation_already_linked_different_workspace(
    mock_manager,
):
    mock_workspace = MagicMock(id=2, status='active')
    mock_existing_user = MagicMock(jira_workspace_id=1)  # Different workspace

    mock_manager.integration_store.get_workspace_by_name.return_value = mock_workspace
    mock_manager.integration_store.get_user_by_active_workspace.return_value = (
        mock_existing_user
    )

    with pytest.raises(HTTPException) as exc_info:
        await _handle_workspace_link_creation(
            'user1', 'jira_user_123', 'test-workspace'
        )
    assert exc_info.value.status_code == 400
    assert 'You already have an active workspace link' in exc_info.value.detail


@pytest.mark.asyncio
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_handle_workspace_link_creation_reactivate_existing_link(mock_manager):
    mock_workspace = MagicMock(id=1, status='active')
    mock_existing_link = MagicMock()

    mock_manager.integration_store.get_workspace_by_name.return_value = mock_workspace
    mock_manager.integration_store.get_user_by_active_workspace.return_value = None
    mock_manager.integration_store.get_user_by_keycloak_id_and_workspace.return_value = mock_existing_link

    await _handle_workspace_link_creation('user1', 'jira_user_123', 'test-workspace')

    mock_manager.integration_store.update_user_integration_status.assert_called_once_with(
        'user1', 'active'
    )
    mock_manager.integration_store.create_workspace_link.assert_not_called()


@pytest.mark.asyncio
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_handle_workspace_link_creation_create_new_link(mock_manager):
    mock_workspace = MagicMock(id=1, status='active')

    mock_manager.integration_store.get_workspace_by_name.return_value = mock_workspace
    mock_manager.integration_store.get_user_by_active_workspace.return_value = None
    mock_manager.integration_store.get_user_by_keycloak_id_and_workspace.return_value = None

    await _handle_workspace_link_creation('user1', 'jira_user_123', 'test-workspace')

    mock_manager.integration_store.create_workspace_link.assert_called_once_with(
        keycloak_user_id='user1',
        jira_user_id='jira_user_123',
        jira_workspace_id=1,
    )
    mock_manager.integration_store.update_user_integration_status.assert_not_called()


@pytest.mark.asyncio
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_validate_workspace_update_permissions_workspace_not_found(mock_manager):
    mock_manager.integration_store.get_workspace_by_name.return_value = None

    with pytest.raises(HTTPException) as exc_info:
        await _validate_workspace_update_permissions('user1', 'nonexistent-workspace')
    assert exc_info.value.status_code == 404
    assert 'Workspace "nonexistent-workspace" not found' in exc_info.value.detail


@pytest.mark.asyncio
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_validate_workspace_update_permissions_not_admin(mock_manager):
    mock_workspace = MagicMock(admin_user_id='different_user')
    mock_manager.integration_store.get_workspace_by_name.return_value = mock_workspace

    with pytest.raises(HTTPException) as exc_info:
        await _validate_workspace_update_permissions('user1', 'test-workspace')
    assert exc_info.value.status_code == 403
    assert (
        'You do not have permission to update this workspace' in exc_info.value.detail
    )


@pytest.mark.asyncio
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_validate_workspace_update_permissions_wrong_linked_workspace(
    mock_manager,
):
    mock_workspace = MagicMock(id=1, admin_user_id='user1')
    mock_user_link = MagicMock(jira_workspace_id=2)  # Different workspace

    mock_manager.integration_store.get_workspace_by_name.return_value = mock_workspace
    mock_manager.integration_store.get_user_by_active_workspace.return_value = (
        mock_user_link
    )

    with pytest.raises(HTTPException) as exc_info:
        await _validate_workspace_update_permissions('user1', 'test-workspace')
    assert exc_info.value.status_code == 403
    assert (
        'You can only update the workspace you are currently linked to'
        in exc_info.value.detail
    )


@pytest.mark.asyncio
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_validate_workspace_update_permissions_success(mock_manager):
    mock_workspace = MagicMock(id=1, admin_user_id='user1')
    mock_user_link = MagicMock(jira_workspace_id=1)

    mock_manager.integration_store.get_workspace_by_name.return_value = mock_workspace
    mock_manager.integration_store.get_user_by_active_workspace.return_value = (
        mock_user_link
    )

    result = await _validate_workspace_update_permissions('user1', 'test-workspace')
    assert result == mock_workspace


@pytest.mark.asyncio
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_validate_workspace_update_permissions_no_current_link(mock_manager):
    mock_workspace = MagicMock(id=1, admin_user_id='user1')

    mock_manager.integration_store.get_workspace_by_name.return_value = mock_workspace
    mock_manager.integration_store.get_user_by_active_workspace.return_value = None

    result = await _validate_workspace_update_permissions('user1', 'test-workspace')
    assert result == mock_workspace


# Tests for OAuth URL encoding
class TestJiraOAuthUrlEncoding:
    """Tests to verify OAuth authorization URLs are properly URL-encoded."""

    @pytest.mark.asyncio
    @patch('server.routes.integration.jira.get_user_auth')
    @patch('server.routes.integration.jira.redis_client')
    async def test_create_jira_workspace_url_encoding(
        self, mock_redis, mock_get_auth, mock_request, mock_user_auth
    ):
        """Test that create_jira_workspace properly URL-encodes the authorization URL."""
        mock_get_auth.return_value = mock_user_auth
        mock_redis.setex.return_value = True
        workspace_data = JiraWorkspaceCreate(
            workspace_name='test-workspace',
            webhook_secret='secret',
            svc_acc_email='svc@test.com',
            svc_acc_api_key='key',
            is_active=True,
        )

        response = await create_jira_workspace(mock_request, workspace_data)
        content = json.loads(response.body)

        auth_url = content['authorizationUrl']
        # Verify no raw spaces in the URL (spaces should be encoded as + or %20)
        assert ' ' not in auth_url
        # Verify scope parameter contains encoded scopes (+ is valid URL encoding for space)
        assert 'scope=read%3Ame+read%3Ajira-user+read%3Ajira-work' in auth_url
        # Verify redirect_uri is properly encoded
        assert 'redirect_uri=https%3A%2F%2F' in auth_url

    @pytest.mark.asyncio
    @patch('server.routes.integration.jira.get_user_auth')
    @patch('server.routes.integration.jira.redis_client')
    async def test_create_workspace_link_url_encoding(
        self, mock_redis, mock_get_auth, mock_request, mock_user_auth
    ):
        """Test that create_workspace_link properly URL-encodes the authorization URL."""
        mock_get_auth.return_value = mock_user_auth
        mock_redis.setex.return_value = True
        link_data = JiraLinkCreate(workspace_name='test-workspace')

        response = await create_workspace_link(mock_request, link_data)
        content = json.loads(response.body)

        auth_url = content['authorizationUrl']
        # Verify no raw spaces in the URL (spaces should be encoded as + or %20)
        assert ' ' not in auth_url
        # Verify scope parameter contains encoded scopes (+ is valid URL encoding for space)
        assert 'scope=read%3Ame+read%3Ajira-user+read%3Ajira-work' in auth_url
        # Verify redirect_uri is properly encoded
        assert 'redirect_uri=https%3A%2F%2F' in auth_url


# Tests for org scoping and the non-OAuth (email-match) mode


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.redis_client')
async def test_create_jira_workspace_oauth_session_includes_org_id(
    mock_redis, mock_get_auth, mock_request, mock_user_auth
):
    """The OAuth session carries the caller's effective org so the callback can
    stamp it onto the workspace."""
    org_id = uuid4()
    mock_user_auth.get_effective_org_id = AsyncMock(return_value=org_id)
    mock_get_auth.return_value = mock_user_auth
    mock_redis.setex.return_value = True
    workspace_data = JiraWorkspaceCreate(
        workspace_name='test-workspace',
        webhook_secret='secret',
        svc_acc_email='svc@test.com',
        svc_acc_api_key='key',
        is_active=True,
    )

    await create_jira_workspace(mock_request, workspace_data)

    session_json = mock_redis.setex.call_args.args[2]
    assert json.loads(session_json)['org_id'] == str(org_id)


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
@patch('server.routes.integration.jira.JIRA_ENABLE_OAUTH', False)
@patch(
    'server.routes.integration.jira._handle_workspace_link_creation',
    new_callable=AsyncMock,
)
@patch(
    'server.routes.integration.jira._validate_service_account',
    new_callable=AsyncMock,
)
@patch(
    'server.routes.integration.jira._resolve_jira_cloud_id',
    new_callable=AsyncMock,
)
async def test_create_jira_workspace_oauth_disabled_creates_org_scoped_workspace(
    mock_resolve_cloud_id,
    mock_validate_svc,
    mock_handle_link,
    mock_manager,
    mock_get_auth,
    mock_request,
    mock_user_auth,
):
    """With OAuth disabled the workspace is created directly, stamped with the
    caller's org, and the admin is auto-linked with the email-mode sentinel."""
    org_id = uuid4()
    mock_user_auth.get_effective_org_id = AsyncMock(return_value=org_id)
    mock_get_auth.return_value = mock_user_auth
    mock_resolve_cloud_id.return_value = 'cloud-123'
    mock_manager.integration_store.get_workspace_by_name.return_value = None
    mock_workspace = MagicMock(id=10)
    mock_workspace.name = 'test.atlassian.net'
    mock_manager.integration_store.create_workspace.return_value = mock_workspace

    workspace_data = JiraWorkspaceCreate(
        workspace_name='test.atlassian.net',
        webhook_secret='secret',
        svc_acc_email='svc@test.com',
        svc_acc_api_key='key',
        is_active=True,
    )

    with patch('server.routes.integration.jira.token_manager') as mock_token_manager:
        mock_token_manager.encrypt_text.side_effect = lambda x: f'enc_{x}'
        response = await create_jira_workspace(mock_request, workspace_data)

    content = json.loads(response.body)
    assert content['success'] is True
    assert content['redirect'] is False
    assert content['eventsUrl'].endswith('/integration/jira/events')

    mock_validate_svc.assert_awaited_once_with('cloud-123', 'svc@test.com', 'key')
    create_kwargs = mock_manager.integration_store.create_workspace.call_args.kwargs
    assert create_kwargs['org_id'] == org_id
    assert create_kwargs['jira_cloud_id'] == 'cloud-123'
    assert create_kwargs['admin_user_id'] == 'test_user_id'
    mock_handle_link.assert_awaited_once_with(
        'test_user_id',
        'unavailable',
        'test.atlassian.net',
        require_active_workspace=True,
    )


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
@patch('server.routes.integration.jira.JIRA_ENABLE_OAUTH', False)
@patch(
    'server.routes.integration.jira._handle_workspace_link_creation',
    new_callable=AsyncMock,
)
@patch(
    'server.routes.integration.jira._validate_service_account',
    new_callable=AsyncMock,
)
@patch(
    'server.routes.integration.jira._resolve_jira_cloud_id',
    new_callable=AsyncMock,
)
@patch(
    'server.routes.integration.jira._validate_workspace_update_permissions',
    new_callable=AsyncMock,
)
async def test_create_jira_workspace_oauth_disabled_updates_existing_workspace(
    mock_validate_update,
    mock_resolve_cloud_id,
    mock_validate_svc,
    mock_handle_link,
    mock_manager,
    mock_get_auth,
    mock_request,
    mock_user_auth,
):
    """An existing workspace is permission-checked and updated in place."""
    org_id = uuid4()
    mock_user_auth.get_effective_org_id = AsyncMock(return_value=org_id)
    mock_get_auth.return_value = mock_user_auth
    mock_resolve_cloud_id.return_value = 'cloud-123'
    existing = MagicMock(id=10)
    existing.name = 'test.atlassian.net'
    mock_manager.integration_store.get_workspace_by_name.return_value = existing
    mock_manager.integration_store.update_workspace.return_value = existing

    workspace_data = JiraWorkspaceCreate(
        workspace_name='test.atlassian.net',
        webhook_secret='secret',
        svc_acc_email='svc@test.com',
        svc_acc_api_key='key',
        is_active=True,
    )

    with patch('server.routes.integration.jira.token_manager') as mock_token_manager:
        mock_token_manager.encrypt_text.side_effect = lambda x: f'enc_{x}'
        await create_jira_workspace(mock_request, workspace_data)

    mock_validate_update.assert_awaited_once_with('test_user_id', 'test.atlassian.net')
    mock_manager.integration_store.create_workspace.assert_not_called()
    update_kwargs = mock_manager.integration_store.update_workspace.call_args.kwargs
    assert update_kwargs['id'] == 10
    assert update_kwargs['org_id'] == org_id


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
@patch('server.routes.integration.jira.JIRA_ENABLE_OAUTH', False)
@patch(
    'server.routes.integration.jira._handle_workspace_link_creation',
    new_callable=AsyncMock,
)
@patch(
    'server.routes.integration.jira._validate_service_account',
    new_callable=AsyncMock,
)
@patch(
    'server.routes.integration.jira._resolve_jira_cloud_id',
    new_callable=AsyncMock,
)
@patch(
    'server.routes.integration.jira._validate_workspace_update_permissions',
    new_callable=AsyncMock,
)
async def test_create_jira_workspace_oauth_disabled_keeps_stored_secrets_when_omitted(
    mock_validate_update,
    mock_resolve_cloud_id,
    mock_validate_svc,
    mock_handle_link,
    mock_manager,
    mock_get_auth,
    mock_request,
    mock_user_auth,
):
    """Editing without re-entering secrets keeps the stored webhook secret and
    API token, validates the changed email against the stored token, and still
    applies the new active state."""
    mock_get_auth.return_value = mock_user_auth
    mock_resolve_cloud_id.return_value = 'cloud-123'
    existing = MagicMock(
        id=10, webhook_secret='enc_old-secret', svc_acc_api_key='enc_old-key'
    )
    existing.name = 'test.atlassian.net'
    mock_manager.integration_store.get_workspace_by_name.return_value = existing
    mock_manager.integration_store.update_workspace.return_value = existing
    workspace_data = JiraWorkspaceCreate(
        workspace_name='test.atlassian.net',
        svc_acc_email='new-svc@test.com',
        is_active=False,
    )

    with patch('server.routes.integration.jira.token_manager') as mock_token_manager:
        mock_token_manager.decrypt_text.side_effect = lambda x: x.removeprefix('enc_')
        mock_token_manager.encrypt_text.side_effect = lambda x: f'enc_{x}'
        await create_jira_workspace(mock_request, workspace_data)

    mock_validate_svc.assert_awaited_once_with(
        'cloud-123', 'new-svc@test.com', 'old-key'
    )
    update_kwargs = mock_manager.integration_store.update_workspace.call_args.kwargs
    assert update_kwargs['encrypted_webhook_secret'] == 'enc_old-secret'
    assert update_kwargs['encrypted_svc_acc_api_key'] == 'enc_old-key'
    assert update_kwargs['svc_acc_email'] == 'new-svc@test.com'
    assert update_kwargs['status'] == 'inactive'
    mock_manager.integration_store.create_workspace.assert_not_called()


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
@patch('server.routes.integration.jira.JIRA_ENABLE_OAUTH', False)
@patch(
    'server.routes.integration.jira._handle_workspace_link_creation',
    new_callable=AsyncMock,
)
@patch(
    'server.routes.integration.jira._validate_service_account',
    new_callable=AsyncMock,
)
@patch(
    'server.routes.integration.jira._resolve_jira_cloud_id',
    new_callable=AsyncMock,
)
@patch(
    'server.routes.integration.jira._validate_workspace_update_permissions',
    new_callable=AsyncMock,
)
async def test_create_jira_workspace_oauth_disabled_replaces_only_submitted_secret(
    mock_validate_update,
    mock_resolve_cloud_id,
    mock_validate_svc,
    mock_handle_link,
    mock_manager,
    mock_get_auth,
    mock_request,
    mock_user_auth,
):
    """A newly entered API token replaces the stored one while the omitted
    webhook secret is preserved."""
    mock_get_auth.return_value = mock_user_auth
    mock_resolve_cloud_id.return_value = 'cloud-123'
    existing = MagicMock(
        id=10, webhook_secret='enc_old-secret', svc_acc_api_key='enc_old-key'
    )
    existing.name = 'test.atlassian.net'
    mock_manager.integration_store.get_workspace_by_name.return_value = existing
    mock_manager.integration_store.update_workspace.return_value = existing
    workspace_data = JiraWorkspaceCreate(
        workspace_name='test.atlassian.net',
        svc_acc_email='svc@test.com',
        svc_acc_api_key='new-key',
        is_active=True,
    )

    with patch('server.routes.integration.jira.token_manager') as mock_token_manager:
        mock_token_manager.decrypt_text.side_effect = lambda x: x.removeprefix('enc_')
        mock_token_manager.encrypt_text.side_effect = lambda x: f'enc_{x}'
        await create_jira_workspace(mock_request, workspace_data)

    mock_validate_svc.assert_awaited_once_with('cloud-123', 'svc@test.com', 'new-key')
    update_kwargs = mock_manager.integration_store.update_workspace.call_args.kwargs
    assert update_kwargs['encrypted_webhook_secret'] == 'enc_old-secret'
    assert update_kwargs['encrypted_svc_acc_api_key'] == 'enc_new-key'


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_create_jira_workspace_requires_secrets_for_new_workspace(
    mock_manager, mock_get_auth, mock_request, mock_user_auth
):
    """Secrets are only optional when editing: a new workspace without them is
    rejected before anything is created."""
    mock_get_auth.return_value = mock_user_auth
    mock_manager.integration_store.get_workspace_by_name.return_value = None
    workspace_data = JiraWorkspaceCreate(
        workspace_name='test.atlassian.net',
        svc_acc_email='svc@test.com',
        is_active=True,
    )

    with pytest.raises(HTTPException) as exc_info:
        await create_jira_workspace(mock_request, workspace_data)

    assert exc_info.value.status_code == 400
    assert 'required when configuring a new workspace' in exc_info.value.detail
    mock_manager.integration_store.create_workspace.assert_not_called()


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.redis_client')
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
@patch('server.routes.integration.jira.JIRA_ENABLE_OAUTH', True)
@patch(
    'server.routes.integration.jira._validate_workspace_update_permissions',
    new_callable=AsyncMock,
)
async def test_create_jira_workspace_oauth_session_keeps_stored_secrets_when_omitted(
    mock_validate_update,
    mock_manager,
    mock_redis,
    mock_get_auth,
    mock_request,
    mock_user_auth,
):
    """In OAuth mode an edit that omits a secret carries the stored value into
    the OAuth session, after the admin permission check, so the callback keeps
    it."""
    mock_get_auth.return_value = mock_user_auth
    mock_redis.setex.return_value = True
    existing = MagicMock(
        id=10, webhook_secret='enc_old-secret', svc_acc_api_key='enc_old-key'
    )
    existing.name = 'test.atlassian.net'
    mock_manager.integration_store.get_workspace_by_name.return_value = existing
    workspace_data = JiraWorkspaceCreate(
        workspace_name='test.atlassian.net',
        webhook_secret='new-secret',
        svc_acc_email='svc@test.com',
        is_active=True,
    )

    with patch('server.routes.integration.jira.token_manager') as mock_token_manager:
        mock_token_manager.decrypt_text.side_effect = lambda x: x.removeprefix('enc_')
        response = await create_jira_workspace(mock_request, workspace_data)

    assert json.loads(response.body)['redirect'] is True
    mock_validate_update.assert_awaited_once_with('test_user_id', 'test.atlassian.net')
    session = json.loads(mock_redis.setex.call_args.args[2])
    assert session['webhook_secret'] == 'new-secret'
    assert session['svc_acc_api_key'] == 'old-key'


@pytest.mark.asyncio
async def test_resolve_jira_cloud_id_success():
    httpx_mock = create_httpx_mock(get_response={'cloudId': 'cloud-abc'})

    with patch('httpx.AsyncClient', return_value=httpx_mock):
        cloud_id = await _resolve_jira_cloud_id('test.atlassian.net')

    assert cloud_id == 'cloud-abc'


@pytest.mark.asyncio
async def test_resolve_jira_cloud_id_unresolvable_site_returns_400():
    httpx_mock = create_httpx_mock(get_response={})

    with patch('httpx.AsyncClient', return_value=httpx_mock):
        with pytest.raises(HTTPException) as exc_info:
            await _resolve_jira_cloud_id('unknown.example.com')

    assert exc_info.value.status_code == 400
    assert 'Could not resolve Jira Cloud site' in exc_info.value.detail


@pytest.mark.asyncio
async def test_validate_service_account_success():
    httpx_mock = create_httpx_mock(get_response={'accountId': 'svc'})

    with patch('httpx.AsyncClient', return_value=httpx_mock):
        await _validate_service_account('cloud-123', 'svc@test.com', 'key')

    client = httpx_mock.__aenter__.return_value
    assert client.get.call_args.kwargs['auth'] == ('svc@test.com', 'key')


@pytest.mark.asyncio
async def test_validate_service_account_rejected_returns_400():
    rejected = MagicMock(status_code=401)
    mock_client = AsyncMock()
    mock_client.get = AsyncMock(return_value=rejected)
    httpx_mock = AsyncMock()
    httpx_mock.__aenter__ = AsyncMock(return_value=mock_client)
    httpx_mock.__aexit__ = AsyncMock(return_value=None)

    with patch('httpx.AsyncClient', return_value=httpx_mock):
        with pytest.raises(HTTPException) as exc_info:
            await _validate_service_account('cloud-123', 'svc@test.com', 'bad-key')

    assert exc_info.value.status_code == 400
    assert 'service account' in exc_info.value.detail


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.redis_client')
@patch('server.routes.integration.jira.JIRA_ENABLE_OAUTH', False)
@patch(
    'server.routes.integration.jira._handle_workspace_link_creation',
    new_callable=AsyncMock,
)
async def test_create_workspace_link_oauth_disabled_links_directly(
    mock_handle_link, mock_redis, mock_get_auth, mock_request, mock_user_auth
):
    """With OAuth disabled a link is created directly, without an OAuth session."""
    mock_get_auth.return_value = mock_user_auth
    link_data = JiraLinkCreate(workspace_name='test-workspace')

    response = await create_workspace_link(mock_request, link_data)
    content = json.loads(response.body)

    assert content['success'] is True
    assert content['redirect'] is False
    mock_handle_link.assert_awaited_once_with(
        'test_user_id', 'unavailable', 'test-workspace'
    )
    mock_redis.setex.assert_not_called()


@pytest.mark.asyncio
@patch('server.routes.integration.jira.redis_client')
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
@patch(
    'server.routes.integration.jira._handle_workspace_link_creation',
    new_callable=AsyncMock,
)
async def test_jira_callback_passes_org_id_to_workspace_creation(
    mock_handle_link, mock_manager, mock_redis, mock_request
):
    """The org id captured at setup time is stamped onto the created workspace."""
    org_id = uuid4()
    state = 'test_state'
    session_data = {
        'operation_type': 'workspace_integration',
        'keycloak_user_id': 'user1',
        'org_id': str(org_id),
        'target_workspace': 'test.atlassian.net',
        'webhook_secret': 'secret',
        'svc_acc_email': 'email@test.com',
        'svc_acc_api_key': 'apikey',
        'is_active': True,
        'state': state,
    }
    mock_redis.get.return_value = json.dumps(session_data)
    httpx_mock = create_httpx_mock(
        post_response={'access_token': 'token'},
        get_responses={
            'accessible-resources': [{'url': 'https://test.atlassian.net'}],
            '/me': {'account_id': 'jira_user_123'},
        },
    )
    mock_manager.integration_store.get_workspace_by_name.return_value = None

    with patch('server.routes.integration.jira.token_manager') as mock_token_manager:
        with patch('httpx.AsyncClient', return_value=httpx_mock):
            mock_token_manager.encrypt_text.side_effect = lambda x: f'enc_{x}'
            await jira_callback(mock_request, 'test_code', state)

    create_kwargs = mock_manager.integration_store.create_workspace.call_args.kwargs
    assert create_kwargs['org_id'] == UUID(str(org_id))


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_get_jira_instance_status_configured(
    mock_manager, mock_get_auth, mock_request, mock_user_auth
):
    org_id = uuid4()
    mock_user_auth.get_effective_org_id = AsyncMock(return_value=org_id)
    mock_get_auth.return_value = mock_user_auth
    mock_workspace = MagicMock()
    mock_workspace.name = 'test.atlassian.net'
    mock_manager.integration_store.get_active_workspace_for_org.return_value = (
        mock_workspace
    )

    response = await get_jira_instance_status(mock_request)

    assert response.configured is True
    assert response.host == 'test.atlassian.net'
    mock_manager.integration_store.get_active_workspace_for_org.assert_awaited_once_with(
        org_id
    )


@pytest.mark.asyncio
@patch('server.routes.integration.jira.get_user_auth')
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_get_jira_instance_status_not_configured(
    mock_manager, mock_get_auth, mock_request, mock_user_auth
):
    mock_user_auth.get_effective_org_id = AsyncMock(return_value=uuid4())
    mock_get_auth.return_value = mock_user_auth
    mock_manager.integration_store.get_active_workspace_for_org.return_value = None

    response = await get_jira_instance_status(mock_request)

    assert response.configured is False
    assert response.host is None


@pytest.mark.asyncio
@patch('server.routes.integration.jira.jira_manager', new_callable=AsyncMock)
async def test_handle_workspace_link_creation_inactive_workspace_allowed_when_not_required(
    mock_manager,
):
    """Saving an integration as inactive still links the admin: the active-status
    gate is skipped when require_active_workspace is False."""
    mock_workspace = MagicMock(id=1, status='inactive')
    mock_manager.integration_store.get_workspace_by_name.return_value = mock_workspace
    mock_manager.integration_store.get_user_by_active_workspace.return_value = None
    mock_manager.integration_store.get_user_by_keycloak_id_and_workspace.return_value = None

    await _handle_workspace_link_creation(
        'user1', 'unavailable', 'test-workspace', require_active_workspace=False
    )

    mock_manager.integration_store.create_workspace_link.assert_called_once_with(
        keycloak_user_id='user1',
        jira_user_id='unavailable',
        jira_workspace_id=1,
    )
