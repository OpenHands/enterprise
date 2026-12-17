from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute
from starlette.requests import Request

from server.gitlab_relay import automation_attempt


async def _endpoint():
    pass


def _request(method, path, *, query='', path_params=None):
    return Request(
        {
            'type': 'http',
            'method': method,
            'path': path,
            'query_string': query.encode(),
            'path_params': path_params or {},
            'route': APIRoute(path, _endpoint, methods=[method]),
            'headers': [],
        }
    )


@pytest.fixture
def scope(monkeypatch):
    run = uuid4()
    user = uuid4()
    org = uuid4()
    sandbox = 'brokered-sandbox'
    task = uuid4()
    allocation = SimpleNamespace(user_id=user, org_id=org, sandbox_id=sandbox)
    launch = SimpleNamespace(
        created_by_user_id=str(user),
        deleted_at=None,
        request={
            'brokered_automation': {
                'run_id': str(run),
                'project_id': 42,
                'host': 'gitlab.example.com',
            }
        },
    )

    async def fetch(model, identifier):
        if model is automation_attempt.BrokeredSandboxAllocation:
            return allocation if identifier == run else None
        return launch if identifier == task else None

    @asynccontextmanager
    async def session():
        yield SimpleNamespace(get=AsyncMock(side_effect=fetch))

    monkeypatch.setattr(automation_attempt, 'a_session_maker', session)
    return SimpleNamespace(
        run=run, user=str(user), org=org, sandbox=sandbox, task=task, launch=launch
    )


async def test_automation_attempt_scope_permits_its_run(scope):
    for request in (
        _request('POST', '/api/v1/app-conversations/brokered-automation'),
        _request('GET', '/api/v1/app-conversations', query=f'ids={scope.run}'),
        _request(
            'GET', '/api/v1/app-conversations/start-tasks', query=f'ids={scope.task}'
        ),
        _request('GET', '/api/v1/sandboxes', query=f'id={scope.sandbox}'),
        _request(
            'DELETE',
            '/api/v1/sandboxes/{sandbox_id}',
            path_params={'sandbox_id': scope.sandbox},
        ),
    ):
        await automation_attempt.enforce_attempt_scope(
            request, automation_attempt._key_name(scope.run), scope.user, scope.org
        )


async def test_automation_attempt_scope_rejects_unrelated_access(scope):
    for request in (
        _request('POST', '/api/v1/app-conversations'),
        _request('GET', '/api/v1/settings'),
        _request(
            'GET', '/api/v1/app-conversations', query=f'ids={scope.run}&ids={uuid4()}'
        ),
        _request(
            'GET', '/api/v1/app-conversations/start-tasks', query=f'ids={uuid4()}'
        ),
        _request('GET', '/api/v1/sandboxes', query='id=other-sandbox'),
        _request(
            'DELETE',
            '/api/v1/sandboxes/{sandbox_id}',
            path_params={'sandbox_id': 'other-sandbox'},
        ),
    ):
        with pytest.raises(HTTPException) as caught:
            await automation_attempt.enforce_attempt_scope(
                request, automation_attempt._key_name(scope.run), scope.user, scope.org
            )
        assert caught.value.status_code == 403


@pytest.mark.parametrize(
    'change',
    [
        {'deleted_at': datetime(2026, 1, 1, tzinfo=UTC)},
        {'request': {'brokered_automation': {'run_id': 'not-a-uuid'}}},
        {'request': None},
    ],
    ids=['soft-deleted', 'invalid-json', 'missing-request'],
)
async def test_automation_attempt_scope_rejects_unusable_start_tasks(scope, change):
    for name, value in change.items():
        setattr(scope.launch, name, value)
    request = _request(
        'GET', '/api/v1/app-conversations/start-tasks', query=f'ids={scope.task}'
    )
    with pytest.raises(HTTPException) as caught:
        await automation_attempt.enforce_attempt_scope(
            request, automation_attempt._key_name(scope.run), scope.user, scope.org
        )
    assert caught.value.status_code == 403
