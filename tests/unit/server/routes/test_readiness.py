from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from server import dependency_checks
from server.routes.readiness import readiness_router


@pytest.mark.parametrize(
    ('unavailable', 'status', 'body'),
    [
        (None, 200, 'OK'),
        ('check_database', 503, {'detail': 'Database is not accessible: unavailable'}),
        ('check_redis', 503, {'detail': 'Redis cache is not accessible: unavailable'}),
    ],
)
async def test_readiness_endpoint_keeps_its_dependency_responses(
    monkeypatch, unavailable, status, body
):
    for probe in ('check_database', 'check_redis'):
        error = ConnectionError('unavailable') if probe == unavailable else None
        monkeypatch.setattr(dependency_checks, probe, AsyncMock(side_effect=error))
    app = FastAPI()
    app.include_router(readiness_router)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='http://test'
    ) as client:
        response = await client.get('/ready')

    assert response.status_code == status
    assert response.json() == body
