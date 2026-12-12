"""Tests for the sandbox router's lifecycle routes over HTTP."""

import logging
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openhands.app_server.sandbox.preset_sandbox_spec_service import (
    PresetSandboxSpecService,
)
from openhands.app_server.sandbox.sandbox_models import (
    ExposedUrl,
    SandboxInfo,
    SandboxPage,
    SandboxStatus,
)
from openhands.app_server.sandbox.sandbox_router import (
    router as sandbox_router,
)
from openhands.app_server.sandbox.sandbox_router import (
    sandbox_service_dependency,
    user_context_dependency,
)
from openhands.app_server.sandbox.sandbox_spec_service import resolve_sandbox_spec
from openhands.app_server.user_auth import allows_sandbox_credentials
from openhands.app_server.utils.dependencies import check_session_api_key
from server.licensing.limits import FirstSuperAdminOnlyError


def _build_app(sandbox_service: AsyncMock) -> FastAPI:
    """Mount the real sandbox router with the auth and service layers mocked."""
    app = FastAPI()
    app.dependency_overrides[check_session_api_key] = lambda: None
    app.dependency_overrides[sandbox_service_dependency.dependency] = lambda: (
        sandbox_service
    )
    app.include_router(sandbox_router, prefix='/api/v1')
    return app


class TestDeleteSandbox:
    def test_deletes_the_sandbox_named_in_the_path(self):
        """DELETE /api/v1/sandboxes/{sandbox_id} needs no ?sandbox_id= query.

        Regression test for OHE-3687: the route path and the handler argument
        must share a name, otherwise FastAPI demands the id as a query
        parameter and answers 422.
        """
        sandbox_service = AsyncMock()
        sandbox_service.delete_sandbox = AsyncMock(return_value=True)
        client = TestClient(_build_app(sandbox_service))

        response = client.delete('/api/v1/sandboxes/sb-123')

        assert response.status_code == 200
        sandbox_service.delete_sandbox.assert_awaited_once_with('sb-123')


class TestStartSandbox:
    def test_unavailable_explicit_spec_is_a_client_error(self):
        async def start_sandbox(spec_id: str):
            return await resolve_sandbox_spec(
                spec_id, PresetSandboxSpecService(specs=[]), logging.getLogger(__name__)
            )

        sandbox_service = AsyncMock()
        sandbox_service.start_sandbox.side_effect = start_sandbox
        user_context = AsyncMock()
        user_context.get_user_id.return_value = 'user-123'
        app = _build_app(sandbox_service)
        app.dependency_overrides[user_context_dependency.dependency] = lambda: (
            user_context
        )

        with patch(
            'server.licensing.limits.require_can_start_conversation', AsyncMock()
        ):
            response = TestClient(app).post(
                '/api/v1/sandboxes', params={'sandbox_spec_id': 'excluded'}
            )

        assert response.status_code == 422
        assert response.json()['detail']['code'] == 'sandbox_spec_unavailable'

    def test_refuses_a_sandbox_the_license_does_not_allow(self):
        """POST /api/v1/sandboxes answers 402 and starts no sandbox.

        A client that starts a sandbox starts its conversations on the sandbox
        itself, so the license's limit on conversations applies here too. The
        automation service reads ``error`` to mark the run skipped.
        """
        sandbox_service = AsyncMock()
        user_context = AsyncMock()
        user_context.get_user_id.return_value = 'user-123'
        app = _build_app(sandbox_service)
        app.dependency_overrides[user_context_dependency.dependency] = lambda: (
            user_context
        )
        check = AsyncMock(side_effect=FirstSuperAdminOnlyError())

        with patch('server.licensing.limits.check_can_start_conversation', check):
            response = TestClient(app).post('/api/v1/sandboxes')

        assert response.status_code == 402
        assert response.json() == {
            'detail': {
                'error': 'LICENSE_LIMIT_REACHED',
                'message': (
                    'Without a valid license, only the first Super Admin can '
                    'start conversations.'
                ),
            }
        }
        check.assert_awaited_once_with('user-123')
        sandbox_service.start_sandbox.assert_not_awaited()


def _running_sandbox() -> SandboxInfo:
    return SandboxInfo(
        id='sb-123',
        created_by_user_id='user-123',
        sandbox_spec_id='spec-1',
        status=SandboxStatus.RUNNING,
        session_api_key='session-key',
        exposed_urls=[
            ExposedUrl(
                name='VSCODE', url='https://vscode.example/?tkn=session-key', port=8001
            )
        ],
    )


class TestSandboxCredentials:
    """An API key without sandbox access must not receive the session key."""

    @pytest.mark.parametrize(
        'path, sandboxes',
        [
            pytest.param('/api/v1/sandboxes/search', lambda body: body['items']),
            pytest.param('/api/v1/sandboxes?id=sb-123', lambda body: body),
        ],
        ids=['search', 'batch get'],
    )
    def test_reads_withhold_the_session_key(self, path, sandboxes):
        # Arrange
        sandbox_service = AsyncMock()
        sandbox_service.search_sandboxes.return_value = SandboxPage(
            items=[_running_sandbox()]
        )
        sandbox_service.batch_get_sandboxes.return_value = [_running_sandbox()]
        app = _build_app(sandbox_service)
        app.dependency_overrides[allows_sandbox_credentials] = lambda: False

        # Act
        response = TestClient(app).get(path)

        # Assert
        [sandbox] = sandboxes(response.json())
        assert sandbox['id'] == 'sb-123'
        assert sandbox['session_api_key'] is None
        assert sandbox['exposed_urls'] is None

    def test_start_withholds_the_session_key(self):
        # Arrange
        sandbox_service = AsyncMock()
        sandbox_service.start_sandbox.return_value = _running_sandbox()
        user_context = AsyncMock()
        user_context.get_user_id.return_value = 'user-123'
        app = _build_app(sandbox_service)
        app.dependency_overrides[user_context_dependency.dependency] = lambda: (
            user_context
        )
        app.dependency_overrides[allows_sandbox_credentials] = lambda: False

        # Act
        with patch('server.licensing.limits.check_can_start_conversation', AsyncMock()):
            response = TestClient(app).post('/api/v1/sandboxes')

        # Assert
        sandbox = response.json()
        assert sandbox['id'] == 'sb-123'
        assert sandbox['session_api_key'] is None
        assert sandbox['exposed_urls'] is None

    def test_reads_return_the_session_key_to_a_caller_with_sandbox_access(self):
        # Arrange
        sandbox_service = AsyncMock()
        sandbox_service.search_sandboxes.return_value = SandboxPage(
            items=[_running_sandbox()]
        )
        app = _build_app(sandbox_service)
        app.dependency_overrides[allows_sandbox_credentials] = lambda: True

        # Act
        response = TestClient(app).get('/api/v1/sandboxes/search')

        # Assert
        [sandbox] = response.json()['items']
        assert sandbox['session_api_key'] == 'session-key'
