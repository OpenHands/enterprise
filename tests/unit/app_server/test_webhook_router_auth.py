"""Tests for webhook_router valid_sandbox and valid_conversation functions.

This module tests the webhook authentication and authorization logic.
"""

import contextlib
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException, status
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker

from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversationInfo,
)
from openhands.app_server.app_conversation.sql_app_conversation_info_service import (
    SQLAppConversationInfoService,
)
from openhands.app_server.config_api.config_models import AppMode
from openhands.app_server.event_callback.webhook_router import (
    app_conversation_info_service_dependency,
    event_service_dependency,
    valid_conversation,
    valid_sandbox,
)
from openhands.app_server.event_callback.webhook_router import (
    router as webhook_router,
)
from openhands.app_server.sandbox.sandbox_models import SandboxRecord
from openhands.app_server.user.specifiy_user_context import (
    ADMIN,
    USER_CONTEXT_ATTR,
    SandboxUserContext,
)
from openhands.app_server.user.user_models import LOCAL_USER_ID


class MockRequestState:
    """A mock request state that tracks attribute assignments."""

    def __init__(self):
        self._state = {}
        self._attributes = {}

    def __setattr__(self, name, value):
        if name.startswith('_'):
            super().__setattr__(name, value)
        else:
            self._attributes[name] = value

    def __getattr__(self, name):
        if name in self._attributes:
            return self._attributes[name]
        raise AttributeError(
            f"'{type(self).__name__}' object has no attribute '{name}'"
        )


def create_mock_request():
    """Create a mock FastAPI Request object with proper state."""
    request = MagicMock()
    request.state = MockRequestState()
    return request


def test_webhook_db_dependencies_close_before_background_tasks():
    assert app_conversation_info_service_dependency.scope == 'function'
    assert event_service_dependency.scope == 'function'


def create_sandbox_service_context_manager(sandbox_service):
    """Create an async context manager that yields the given sandbox service."""

    @contextlib.asynccontextmanager
    async def _context_manager(state, request=None):
        yield sandbox_service

    return _context_manager


async def call_valid_conversation(conversation_id, sandbox_record, service):
    with patch(
        'openhands.app_server.event_callback.webhook_router.get_app_conversation_info_service',
        create_sandbox_service_context_manager(service),
    ):
        return await valid_conversation(
            conversation_id=conversation_id,
            sandbox_record=sandbox_record,
        )


class TestValidSandbox:
    """Test suite for valid_sandbox function."""

    @pytest.mark.asyncio
    async def test_valid_sandbox_with_valid_api_key(self):
        """Test that valid API key returns sandbox info and sets user_context."""
        # Arrange
        session_api_key = 'valid-api-key-123'
        user_id = 'user-123'
        expected_sandbox = SandboxRecord(
            id='sandbox-123',
            created_by_user_id=user_id,
        )

        mock_sandbox_service = AsyncMock()
        mock_sandbox_service.get_sandbox_record_by_session_api_key = AsyncMock(
            return_value=expected_sandbox
        )

        mock_request = create_mock_request()

        # Act
        with patch(
            'openhands.app_server.event_callback.webhook_router.get_sandbox_service',
            create_sandbox_service_context_manager(mock_sandbox_service),
        ):
            result = await valid_sandbox(
                request=mock_request,
                session_api_key=session_api_key,
            )

        # Assert
        assert result == expected_sandbox
        mock_sandbox_service.get_sandbox_record_by_session_api_key.assert_called_once_with(
            session_api_key
        )

        # Verify user_context is set correctly on request.state
        assert USER_CONTEXT_ATTR in mock_request.state._attributes
        user_context = mock_request.state._attributes[USER_CONTEXT_ATTR]
        assert isinstance(user_context, SandboxUserContext)
        assert user_context.user_id == user_id
        assert user_context.sandbox_id == expected_sandbox.id

    @pytest.mark.asyncio
    async def test_valid_sandbox_sets_user_context_to_sandbox_owner(self):
        """Test that user_context is set to the sandbox owner's user ID."""
        # Arrange
        session_api_key = 'valid-api-key'
        sandbox_owner_id = 'sandbox-owner-user-id'
        expected_sandbox = SandboxRecord(
            id='sandbox-456',
            created_by_user_id=sandbox_owner_id,
        )

        mock_sandbox_service = AsyncMock()
        mock_sandbox_service.get_sandbox_record_by_session_api_key = AsyncMock(
            return_value=expected_sandbox
        )

        mock_request = create_mock_request()

        # Act
        with patch(
            'openhands.app_server.event_callback.webhook_router.get_sandbox_service',
            create_sandbox_service_context_manager(mock_sandbox_service),
        ):
            await valid_sandbox(
                request=mock_request,
                session_api_key=session_api_key,
            )

        # Assert - user_context should be set to the sandbox owner
        assert USER_CONTEXT_ATTR in mock_request.state._attributes
        user_context = mock_request.state._attributes[USER_CONTEXT_ATTR]
        assert isinstance(user_context, SandboxUserContext)
        assert user_context.user_id == sandbox_owner_id
        assert user_context.sandbox_id == expected_sandbox.id

    @pytest.mark.asyncio
    async def test_valid_sandbox_no_user_context_when_no_user_id(self):
        """Test that user_context is not set when sandbox has no created_by_user_id."""
        # Arrange
        session_api_key = 'valid-api-key'
        expected_sandbox = SandboxRecord(
            id='sandbox-789',
            created_by_user_id=None,
        )

        mock_sandbox_service = AsyncMock()
        mock_sandbox_service.get_sandbox_record_by_session_api_key = AsyncMock(
            return_value=expected_sandbox
        )

        mock_request = create_mock_request()

        # Act
        with patch(
            'openhands.app_server.event_callback.webhook_router.get_sandbox_service',
            create_sandbox_service_context_manager(mock_sandbox_service),
        ):
            result = await valid_sandbox(
                request=mock_request,
                session_api_key=session_api_key,
            )

        # Assert - sandbox is returned but user_context should NOT be set
        assert result == expected_sandbox

        # Verify user_context is NOT set on request.state
        assert USER_CONTEXT_ATTR not in mock_request.state._attributes

    @pytest.mark.asyncio
    async def test_valid_sandbox_no_user_context_when_no_user_id_raises_401_in_saas_mode(
        self,
    ):
        """Test that user_context is not set when sandbox has no created_by_user_id."""
        # Arrange
        session_api_key = 'valid-api-key'
        expected_sandbox = SandboxRecord(
            id='sandbox-789',
            created_by_user_id=None,
        )

        mock_sandbox_service = AsyncMock()
        mock_sandbox_service.get_sandbox_record_by_session_api_key = AsyncMock(
            return_value=expected_sandbox
        )

        mock_request = create_mock_request()

        # Act
        with (
            patch(
                'openhands.app_server.event_callback.webhook_router.get_sandbox_service',
                create_sandbox_service_context_manager(mock_sandbox_service),
            ),
            patch(
                'openhands.app_server.event_callback.webhook_router.app_mode',
                AppMode.SAAS,
            ),
        ):
            with pytest.raises(HTTPException) as excinfo:
                await valid_sandbox(
                    request=mock_request,
                    session_api_key=session_api_key,
                )
            assert excinfo.value.status_code == 401

    @pytest.mark.asyncio
    async def test_valid_sandbox_without_api_key_raises_401(self):
        """Test that missing API key raises 401 error."""
        # Arrange
        mock_request = create_mock_request()

        # Act & Assert
        with pytest.raises(HTTPException) as exc_info:
            await valid_sandbox(
                request=mock_request,
                session_api_key=None,
            )

        assert exc_info.value.status_code == status.HTTP_401_UNAUTHORIZED
        assert 'X-Session-API-Key header is required' in exc_info.value.detail

    @pytest.mark.asyncio
    async def test_valid_sandbox_with_invalid_api_key_raises_401(self):
        """Test that invalid API key raises 401 error."""
        # Arrange
        session_api_key = 'invalid-api-key'
        mock_sandbox_service = AsyncMock()
        mock_sandbox_service.get_sandbox_record_by_session_api_key = AsyncMock(
            return_value=None
        )

        mock_request = create_mock_request()

        # Act & Assert
        with patch(
            'openhands.app_server.event_callback.webhook_router.get_sandbox_service',
            create_sandbox_service_context_manager(mock_sandbox_service),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await valid_sandbox(
                    request=mock_request,
                    session_api_key=session_api_key,
                )

        assert exc_info.value.status_code == status.HTTP_401_UNAUTHORIZED
        assert 'Invalid session API key' in exc_info.value.detail

    @pytest.mark.asyncio
    async def test_valid_sandbox_with_empty_api_key_raises_401(self):
        """Test that empty API key raises 401 error (same as missing key)."""
        # Arrange - empty string is falsy, so it gets rejected at the check
        session_api_key = ''
        mock_sandbox_service = AsyncMock()
        mock_request = create_mock_request()

        # Act & Assert - should raise 401 because empty string fails the truth check
        with pytest.raises(HTTPException) as exc_info:
            await valid_sandbox(
                request=mock_request,
                session_api_key=session_api_key,
            )

        assert exc_info.value.status_code == status.HTTP_401_UNAUTHORIZED
        assert 'X-Session-API-Key header is required' in exc_info.value.detail
        # Verify the sandbox service was NOT called (rejected before lookup)
        mock_sandbox_service.get_sandbox_record_by_session_api_key.assert_not_called()


class TestValidSandboxWebhookKey:
    """valid_sandbox accepts a sandbox's webhook key (OHE-4435)."""

    @staticmethod
    def _service(by_callback=None, by_session=None):
        service = AsyncMock()
        service.get_sandbox_record_by_callback_key = AsyncMock(return_value=by_callback)
        service.get_sandbox_record_by_session_api_key = AsyncMock(
            return_value=by_session
        )
        return service

    @staticmethod
    async def _authenticate(service, **keys):
        with patch(
            'openhands.app_server.event_callback.webhook_router.get_sandbox_service',
            create_sandbox_service_context_manager(service),
        ):
            return await valid_sandbox(request=create_mock_request(), **keys)

    @pytest.mark.asyncio
    async def test_the_webhook_key_is_accepted(self):
        record = SandboxRecord(
            id='sbx', created_by_user_id='user', has_callback_key=True
        )
        service = self._service(by_callback=record)

        result = await self._authenticate(service, callback_key='the-key')

        assert result == record
        service.get_sandbox_record_by_callback_key.assert_awaited_once_with('the-key')
        service.get_sandbox_record_by_session_api_key.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_wrong_or_another_sandboxs_key_is_rejected(self):
        service = self._service(by_callback=None)

        with pytest.raises(HTTPException) as excinfo:
            await self._authenticate(service, callback_key='another-sandboxs-key')

        assert excinfo.value.status_code == status.HTTP_401_UNAUTHORIZED
        assert excinfo.value.detail == 'Invalid callback key'

    @pytest.mark.asyncio
    async def test_a_wrong_webhook_key_is_not_rescued_by_a_valid_session_key(self):
        record = SandboxRecord(id='sbx', created_by_user_id='user')
        service = self._service(by_callback=None, by_session=record)

        with pytest.raises(HTTPException) as excinfo:
            await self._authenticate(
                service, callback_key='wrong', session_api_key='valid-session-key'
            )

        assert excinfo.value.status_code == status.HTTP_401_UNAUTHORIZED
        service.get_sandbox_record_by_session_api_key.assert_not_called()

    @pytest.mark.asyncio
    async def test_the_session_key_is_rejected_for_a_sandbox_with_a_webhook_key(self):
        record = SandboxRecord(
            id='sbx', created_by_user_id='user', has_callback_key=True
        )
        service = self._service(by_session=record)

        with pytest.raises(HTTPException) as excinfo:
            await self._authenticate(service, session_api_key='its-session-key')

        assert excinfo.value.status_code == status.HTTP_401_UNAUTHORIZED
        assert excinfo.value.detail == 'Invalid session API key'

    @pytest.mark.asyncio
    async def test_a_legacy_sandbox_is_accepted_and_the_use_is_counted(self, caplog):
        record = SandboxRecord(id='legacy-sbx', created_by_user_id='user')
        service = self._service(by_session=record)

        with caplog.at_level('INFO'):
            result = await self._authenticate(service, session_api_key='its-key')

        assert result == record
        [entry] = [
            r
            for r in caplog.records
            if r.getMessage() == 'webhooks:legacy_session_key_auth'
        ]
        assert entry.sandbox_id == 'legacy-sbx'

    @pytest.mark.asyncio
    async def test_a_webhook_key_is_not_counted_as_legacy(self, caplog):
        record = SandboxRecord(
            id='sbx', created_by_user_id='user', has_callback_key=True
        )

        with caplog.at_level('INFO'):
            await self._authenticate(
                self._service(by_callback=record), callback_key='the-key'
            )

        assert 'webhooks:legacy_session_key_auth' not in caplog.text

    @pytest.mark.asyncio
    async def test_the_legacy_path_can_be_switched_off(self, monkeypatch):
        monkeypatch.setenv('WEBHOOK_LEGACY_SESSION_KEY_AUTH', 'false')
        legacy = SandboxRecord(id='legacy-sbx', created_by_user_id='user')
        keyed = SandboxRecord(
            id='sbx', created_by_user_id='user', has_callback_key=True
        )

        with pytest.raises(HTTPException) as excinfo:
            await self._authenticate(
                self._service(by_session=legacy), session_api_key='its-key'
            )
        result = await self._authenticate(
            self._service(by_callback=keyed), callback_key='the-key'
        )

        assert excinfo.value.status_code == status.HTTP_401_UNAUTHORIZED
        assert result == keyed

    def test_the_endpoints_read_the_webhook_key_from_its_header(self):
        record = SandboxRecord(
            id='sbx', created_by_user_id='user', has_callback_key=True
        )
        service = self._service(by_callback=record)
        app = FastAPI()
        app.include_router(webhook_router, prefix='/api/v1')
        client = TestClient(app, raise_server_exceptions=False)

        with patch(
            'openhands.app_server.event_callback.webhook_router.get_sandbox_service',
            create_sandbox_service_context_manager(service),
        ):
            response = client.post(
                f'/api/v1/webhooks/events/{uuid4()}',
                json=[],
                headers={'X-Callback-Key': 'the-key'},
            )

        assert response.status_code != status.HTTP_401_UNAUTHORIZED
        service.get_sandbox_record_by_callback_key.assert_awaited_once_with('the-key')


class TestValidConversation:
    """Test suite for valid_conversation function."""

    @pytest.mark.asyncio
    async def test_valid_conversation_existing_returns_info(self):
        """Test that existing conversation returns info."""
        # Arrange
        conversation_id = uuid4()
        sandbox_record = SandboxRecord(
            id='sandbox-123',
            created_by_user_id='user-123',
        )

        expected_info = MagicMock()
        expected_info.created_by_user_id = 'user-123'
        expected_info.sandbox_id = sandbox_record.id

        mock_service = AsyncMock()
        mock_service.get_app_conversation_info = AsyncMock(return_value=expected_info)

        # Act
        result = await call_valid_conversation(
            conversation_id,
            sandbox_record,
            mock_service,
        )

        # Assert
        assert result == expected_info

    @pytest.mark.asyncio
    async def test_valid_conversation_new_creates_stub(self):
        """Test that non-existing conversation creates a stub."""
        # Arrange
        conversation_id = uuid4()
        sandbox_record = SandboxRecord(
            id='sandbox-123',
            created_by_user_id='user-123',
        )

        mock_service = AsyncMock()
        mock_service.get_app_conversation_info = AsyncMock(return_value=None)

        # Act
        result = await call_valid_conversation(
            conversation_id,
            sandbox_record,
            mock_service,
        )

        # Assert
        assert result.id == conversation_id
        assert result.sandbox_id == sandbox_record.id
        assert result.created_by_user_id == sandbox_record.created_by_user_id

    @pytest.mark.asyncio
    async def test_oss_conversation_passes_for_the_local_users_sandbox(
        self, async_engine
    ):
        """The OSS info service stores no owner, yet a saved conversation must
        still match the sandbox the local user started for it."""
        sandbox_record = SandboxRecord(
            id='sandbox-oss', created_by_user_id=LOCAL_USER_ID
        )
        session_maker = async_sessionmaker(async_engine, expire_on_commit=False)
        async with session_maker() as session:
            service = SQLAppConversationInfoService(
                db_session=session, user_context=ADMIN
            )
            saved = await service.save_app_conversation_info(
                AppConversationInfo(
                    id=uuid4(),
                    created_by_user_id=LOCAL_USER_ID,
                    sandbox_id=sandbox_record.id,
                )
            )

            result = await call_valid_conversation(saved.id, sandbox_record, service)

        assert result.id == saved.id
        assert result.created_by_user_id == LOCAL_USER_ID

    @pytest.mark.asyncio
    async def test_valid_conversation_different_user_raises_auth_error(self):
        """Test that conversation from different user raises AuthError."""
        # Arrange
        conversation_id = uuid4()
        sandbox_record = SandboxRecord(
            id='sandbox-123',
            created_by_user_id='user-123',
        )

        # Conversation created by different user
        different_user_info = MagicMock()
        different_user_info.created_by_user_id = 'different-user-id'
        different_user_info.sandbox_id = sandbox_record.id

        mock_service = AsyncMock()
        mock_service.get_app_conversation_info = AsyncMock(
            return_value=different_user_info
        )

        # Act & Assert
        from openhands.app_server.errors import AuthError

        with pytest.raises(AuthError):
            await call_valid_conversation(
                conversation_id,
                sandbox_record,
                mock_service,
            )

    @pytest.mark.asyncio
    async def test_valid_conversation_same_user_succeeds(self):
        """Test that conversation from same user succeeds."""
        # Arrange
        conversation_id = uuid4()
        user_id = 'user-123'
        sandbox_record = SandboxRecord(
            id='sandbox-123',
            created_by_user_id=user_id,
        )

        # Conversation created by same user
        same_user_info = MagicMock()
        same_user_info.created_by_user_id = user_id
        same_user_info.sandbox_id = sandbox_record.id

        mock_service = AsyncMock()
        mock_service.get_app_conversation_info = AsyncMock(return_value=same_user_info)

        # Act
        result = await call_valid_conversation(
            conversation_id,
            sandbox_record,
            mock_service,
        )

        # Assert
        assert result == same_user_info

    @pytest.mark.asyncio
    async def test_valid_conversation_different_sandbox_raises_auth_error(self):
        """A sandbox key cannot authorize another sandbox's conversation."""
        conversation_id = uuid4()
        sandbox_record = SandboxRecord(
            id='sandbox-123',
            created_by_user_id='user-123',
        )
        other_sandbox_info = MagicMock()
        other_sandbox_info.created_by_user_id = sandbox_record.created_by_user_id
        other_sandbox_info.sandbox_id = 'sandbox-456'

        mock_service = AsyncMock()
        mock_service.get_app_conversation_info = AsyncMock(
            return_value=other_sandbox_info
        )

        from openhands.app_server.errors import AuthError

        with pytest.raises(AuthError):
            await call_valid_conversation(
                conversation_id,
                sandbox_record,
                mock_service,
            )


class TestWebhookAuthenticationIntegration:
    """Integration tests for webhook authentication flow."""

    @pytest.mark.asyncio
    async def test_full_auth_flow_valid_key(self):
        """Test complete auth flow with valid API key."""
        # Arrange
        session_api_key = 'valid-api-key'
        sandbox_record = SandboxRecord(
            id='sandbox-123',
            created_by_user_id='user-123',
        )

        mock_sandbox_service = AsyncMock()
        mock_sandbox_service.get_sandbox_record_by_session_api_key = AsyncMock(
            return_value=sandbox_record
        )

        conversation_info = MagicMock()
        conversation_info.created_by_user_id = 'user-123'
        conversation_info.sandbox_id = sandbox_record.id

        mock_conversation_service = AsyncMock()
        mock_conversation_service.get_app_conversation_info = AsyncMock(
            return_value=conversation_info
        )

        mock_request = create_mock_request()

        # Act - Call valid_sandbox first
        with patch(
            'openhands.app_server.event_callback.webhook_router.get_sandbox_service',
            create_sandbox_service_context_manager(mock_sandbox_service),
        ):
            sandbox_result = await valid_sandbox(
                request=mock_request,
                session_api_key=session_api_key,
            )

        # Then call valid_conversation
        conversation_result = await call_valid_conversation(
            uuid4(),
            sandbox_result,
            mock_conversation_service,
        )

        # Assert
        assert sandbox_result.id == 'sandbox-123'
        assert conversation_result.created_by_user_id == 'user-123'

    @pytest.mark.asyncio
    async def test_full_auth_flow_invalid_key_fails(self):
        """Test complete auth flow with invalid API key fails at sandbox validation."""
        # Arrange
        session_api_key = 'invalid-api-key'
        mock_sandbox_service = AsyncMock()
        mock_sandbox_service.get_sandbox_record_by_session_api_key = AsyncMock(
            return_value=None
        )

        mock_request = create_mock_request()

        # Act & Assert - Should fail at valid_sandbox
        with patch(
            'openhands.app_server.event_callback.webhook_router.get_sandbox_service',
            create_sandbox_service_context_manager(mock_sandbox_service),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await valid_sandbox(
                    request=mock_request,
                    session_api_key=session_api_key,
                )

        assert exc_info.value.status_code == status.HTTP_401_UNAUTHORIZED

    @pytest.mark.asyncio
    async def test_full_auth_flow_wrong_user_fails(self):
        """Test complete auth flow with valid key but wrong user fails."""
        # Arrange
        session_api_key = 'valid-api-key'
        sandbox_record = SandboxRecord(
            id='sandbox-123',
            created_by_user_id='user-123',
        )

        mock_sandbox_service = AsyncMock()
        mock_sandbox_service.get_sandbox_record_by_session_api_key = AsyncMock(
            return_value=sandbox_record
        )

        # Conversation created by different user
        different_user_info = MagicMock()
        different_user_info.created_by_user_id = 'different-user'
        different_user_info.sandbox_id = sandbox_record.id

        mock_conversation_service = AsyncMock()
        mock_conversation_service.get_app_conversation_info = AsyncMock(
            return_value=different_user_info
        )

        mock_request = create_mock_request()

        # Act - valid_sandbox succeeds
        with patch(
            'openhands.app_server.event_callback.webhook_router.get_sandbox_service',
            create_sandbox_service_context_manager(mock_sandbox_service),
        ):
            sandbox_result = await valid_sandbox(
                request=mock_request,
                session_api_key=session_api_key,
            )

        # But valid_conversation fails
        from openhands.app_server.errors import AuthError

        with pytest.raises(AuthError):
            await call_valid_conversation(
                uuid4(),
                sandbox_result,
                mock_conversation_service,
            )


class TestWebhookRouterHTTPIntegration:
    """Integration tests for webhook router HTTP layer.

    These tests validate that FastAPI routing correctly extracts conversation_id
    from the request body rather than requiring it as a query parameter.
    """

    def test_conversation_update_endpoint_does_not_require_query_param(self):
        """Test that /webhooks/conversations endpoint accepts conversation_id in body only.

        This test validates the fix for the regression where the endpoint incorrectly
        required conversation_id as a query parameter due to using Depends(valid_conversation).

        The endpoint should:
        1. Accept POST requests without any query parameters
        2. Extract conversation_id from the request body (conversation_info.id)
        3. Return 401 (not 422) when auth fails, proving the request was parsed correctly
        """
        # Create a minimal FastAPI app with just the webhook router
        app = FastAPI()
        app.include_router(webhook_router, prefix='/api/v1')

        client = TestClient(app, raise_server_exceptions=False)

        # Create a valid request body with conversation_id in it
        conversation_id = str(uuid4())
        request_body = {
            'id': conversation_id,
            'execution_status': 'running',
            'agent': {
                'llm': {
                    'model': 'gpt-4',
                },
            },
            'stats': {
                'usage_to_metrics': {},
            },
        }

        # POST to /webhooks/conversations WITHOUT any query parameters
        # If the old bug existed (conversation_id required as query param),
        # FastAPI would return 422 Unprocessable Entity
        response = client.post(
            '/api/v1/webhooks/conversations',
            json=request_body,
            # No X-Session-API-Key header - should fail auth but NOT validation
        )

        # We expect 401 Unauthorized (missing session API key)
        # NOT 422 Unprocessable Entity (which would indicate conversation_id
        # was incorrectly required as a query parameter)
        assert response.status_code == status.HTTP_401_UNAUTHORIZED, (
            f'Expected 401 (auth failure), got {response.status_code}. '
            f'If 422, the endpoint incorrectly requires conversation_id as query param. '
            f'Response: {response.json()}'
        )
        assert response.json()['detail'] == 'X-Session-API-Key header is required'

    def test_events_endpoint_still_requires_conversation_id_in_path(self):
        """Test that /webhooks/events/{conversation_id} correctly requires path param.

        This ensures we didn't accidentally break the events endpoint which legitimately
        requires conversation_id as a path parameter.
        """
        # Create a minimal FastAPI app with just the webhook router
        app = FastAPI()
        app.include_router(webhook_router, prefix='/api/v1')

        client = TestClient(app, raise_server_exceptions=False)

        conversation_id = str(uuid4())
        request_body = []  # Empty events list

        # POST to /webhooks/events/{conversation_id} with path parameter
        response = client.post(
            f'/api/v1/webhooks/events/{conversation_id}',
            json=request_body,
            # No X-Session-API-Key header - should fail auth but NOT validation
        )

        # We expect 401 Unauthorized (missing session API key)
        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        assert response.json()['detail'] == 'X-Session-API-Key header is required'
