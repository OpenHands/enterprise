from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openhands.app_server.app_conversation.app_conversation_models import (
    AppConversationInfo,
)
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
from openhands.sdk.event import ConversationStateUpdateEvent


class _Store:
    def __init__(self, failures: int = 0):
        self.failures = failures
        self.saved: dict[str, object] = {}

    async def save_event(self, conversation_id, event):
        if self.failures:
            self.failures -= 1
            raise RuntimeError('NoSuchBucket')
        self.saved[event.id] = event


@pytest.fixture
def conversation_id():
    return uuid4()


def _client(store: _Store, conversation_id, info_service=None) -> TestClient:
    app = FastAPI()
    app.include_router(webhook_router, prefix='/api/v1')
    app.dependency_overrides[valid_sandbox] = lambda: SandboxRecord(
        id='sandbox-1', created_by_user_id='user-1'
    )
    app.dependency_overrides[valid_conversation] = lambda: AppConversationInfo(
        id=conversation_id, sandbox_id='sandbox', created_by_user_id='user'
    )
    app.dependency_overrides[event_service_dependency.dependency] = lambda: store
    app.dependency_overrides[app_conversation_info_service_dependency.dependency] = (
        lambda: info_service or AsyncMock()
    )
    return TestClient(app, raise_server_exceptions=False)


def _events(n: int) -> list[dict]:
    return [
        ConversationStateUpdateEvent(
            key='execution_status', value='running'
        ).model_dump(mode='json')
        for _ in range(n)
    ]


@pytest.fixture(autouse=True)
def _no_callbacks():
    with patch(
        'openhands.app_server.event_callback.webhook_router._run_callbacks_in_bg_and_close'
    ) as callbacks:
        yield callbacks


def test_storage_failure_is_retryable_and_retry_stores_the_batch(
    conversation_id, _no_callbacks
):
    store = _Store(failures=1)
    client = _client(store, conversation_id)
    batch = _events(3)

    first = client.post(f'/api/v1/webhooks/events/{conversation_id}', json=batch)
    assert first.status_code == 503
    assert len(store.saved) == 2
    _no_callbacks.assert_not_called()

    retry = client.post(f'/api/v1/webhooks/events/{conversation_id}', json=batch)
    assert retry.status_code == 200
    assert sorted(store.saved) == sorted(event['id'] for event in batch)


def test_failure_after_storage_still_acknowledges(conversation_id):
    store = _Store()
    info_service = AsyncMock()
    info_service.process_stats_event.side_effect = RuntimeError('db down')
    client = _client(store, conversation_id, info_service)
    batch = [
        ConversationStateUpdateEvent(key='stats', value={}).model_dump(mode='json'),
        *_events(1),
    ]

    response = client.post(f'/api/v1/webhooks/events/{conversation_id}', json=batch)

    assert response.status_code == 200
    assert len(store.saved) == 2
    info_service.process_stats_event.assert_awaited_once()


class _MixedFailures(_Store):
    def __init__(self, errors: list[BaseException]):
        super().__init__()
        self.errors = errors

    async def save_event(self, conversation_id, event):
        if self.errors:
            raise self.errors.pop(0)
        await super().save_event(conversation_id, event)


@pytest.mark.parametrize(
    'errors, logged',
    [
        ([RuntimeError('a'), RuntimeError('b'), RuntimeError('c')], [RuntimeError]),
        ([RuntimeError('a'), ValueError('b')], [RuntimeError, ValueError]),
    ],
)
def test_logs_one_traceback_per_error_type(conversation_id, errors, logged):
    client = _client(_MixedFailures(errors), conversation_id)
    with patch('openhands.app_server.event_callback.webhook_router._logger') as logger:
        response = client.post(
            f'/api/v1/webhooks/events/{conversation_id}', json=_events(3)
        )

    assert response.status_code == 503
    assert [type(c.kwargs['exc_info']) for c in logger.error.call_args_list] == logged
