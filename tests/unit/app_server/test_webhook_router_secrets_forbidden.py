"""The reason behind each 403 of ``GET /api/v1/webhooks/secrets`` is logged.

The user context is a stub, as in ``test_webhook_router_secrets.py``: what is
under test is which refusal a token's payload reaches.
"""

import logging
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from openhands.app_server.event_callback import webhook_router
from openhands.app_server.event_callback.webhook_router import jwt_dependency, router
from openhands.app_server.services.jwt_service import JwtAudience, JwtService
from openhands.app_server.utils.encryption_key import EncryptionKey
from server.auth.auth_error import AuthError

JWT_SERVICE = JwtService([EncryptionKey(key=SecretStr('a' * 32))])
FORBIDDEN_LOG = 'webhooks:secret_lookup_forbidden'
ORG_ID = str(uuid4())
ORG_PAYLOAD = {'user_id': 'user-1', 'org_id': ORG_ID, 'provider_type': 'github'}


class _UserContext:
    async def get_latest_token(self, provider_type, git_provider_id=None):
        return 'github-token'


def _get(payload: dict, **replaced):
    """Call the route with ``payload`` signed as a lookup token.

    ``replaced`` swaps module-level names of the router for the given values.
    """
    token = JWT_SERVICE.create_jws_token(
        payload=payload, audience=JwtAudience.SECRET_LOOKUP
    )
    app = FastAPI()
    app.include_router(router, prefix='/api/v1')
    app.dependency_overrides[jwt_dependency.dependency] = lambda: JWT_SERVICE
    with ExitStack() as stack:
        for name, value in replaced.items():
            stack.enter_context(patch.object(webhook_router, name, new=value))
        return TestClient(app).get(
            '/api/v1/webhooks/secrets', headers={'X-Access-Token': token}
        )


def _forbidden_logs(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage() == FORBIDDEN_LOG]


@pytest.fixture
def capture_logs(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.INFO)
    return caplog


def test_a_refused_grant_logs_its_reason(capture_logs):
    response = _get(
        {'user_id': 'user-1', 'provider_type': 'gitlab'},
        _gitlab_grant_allowed=AsyncMock(return_value=False),
    )

    assert response.status_code == 403
    (record,) = _forbidden_logs(capture_logs)
    assert record.reason == 'grant_refused'
    assert record.user_id == 'user-1'


def test_a_user_who_is_not_an_active_org_member_logs_its_reason(capture_logs):
    response = _get(ORG_PAYLOAD, is_active_org_member=AsyncMock(return_value=False))

    assert response.status_code == 403
    (record,) = _forbidden_logs(capture_logs)
    assert record.reason == 'not_active_org_member'
    assert record.user_id == 'user-1'
    assert record.org_id == ORG_ID


def test_an_unavailable_user_auth_logs_its_reason_without_its_message(capture_logs):
    response = _get(
        ORG_PAYLOAD,
        is_active_org_member=AsyncMock(return_value=True),
        get_user_auth_for_user=AsyncMock(side_effect=AuthError('sensitive detail')),
    )

    assert response.status_code == 403
    (record,) = _forbidden_logs(capture_logs)
    assert record.reason == 'user_auth_unavailable'
    assert record.error_type == 'AuthError'
    assert 'sensitive detail' not in capture_logs.text


def test_a_user_auth_without_an_org_override_logs_its_reason(capture_logs):
    response = _get(
        ORG_PAYLOAD,
        is_active_org_member=AsyncMock(return_value=True),
        get_user_auth_for_user=AsyncMock(return_value=object()),
    )

    assert response.status_code == 403
    (record,) = _forbidden_logs(capture_logs)
    assert record.reason == 'org_override_unsupported'
    assert record.org_id == ORG_ID


def test_a_refused_org_grant_logs_its_reason_and_consumer(capture_logs):
    response = _get(
        ORG_PAYLOAD,
        _resolve_org_user_context=AsyncMock(return_value=_UserContext()),
        _gitlab_grant_allowed=AsyncMock(return_value=False),
    )

    assert response.status_code == 403
    (record,) = _forbidden_logs(capture_logs)
    assert record.reason == 'org_grant_refused'
    assert record.org_id == ORG_ID
    assert record.consumer is None


def test_an_allowed_lookup_logs_no_forbidden_reason(capture_logs):
    response = _get(
        {'user_id': 'user-1', 'provider_type': 'github'},
        _resolve_user_context=AsyncMock(return_value=_UserContext()),
    )

    assert response.status_code == 200
    assert _forbidden_logs(capture_logs) == []
