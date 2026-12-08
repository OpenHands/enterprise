from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from openhands.app_server.user_auth import get_user_id
from server.routes import training_license
from server.routes.training_license import training_license_router
from server.services.training_license_service import TrainingLicenseStatus

USER_ID = '12345678-1234-5678-1234-567812345678'


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(training_license_router)
    app.dependency_overrides[get_user_id] = lambda: USER_ID
    return AsyncClient(transport=ASGITransport(app=app), base_url='http://test')


@pytest.mark.asyncio
async def test_disabled_program_reports_disabled_and_rejects_changes(client):
    with patch.object(training_license, 'is_training_license_enabled', lambda: False):
        async with client:
            got = await client.get('/api/training-license')
            posted = await client.post('/api/training-license', json={'opted_in': True})

    assert got.status_code == 200
    assert got.json()['enabled'] is False
    assert posted.status_code == 404


@pytest.mark.asyncio
async def test_settings_change_records_the_choice(client):
    record = AsyncMock(return_value=TrainingLicenseStatus(True, True))
    with (
        patch.object(training_license, 'is_training_license_enabled', lambda: True),
        patch.object(training_license.TrainingLicenseService, 'record_choice', record),
    ):
        async with client:
            resp = await client.post('/api/training-license', json={'opted_in': True})

    assert resp.status_code == 200
    assert resp.json() == {
        'enabled': True,
        'opted_in': True,
        'credits_granted': True,
        'credit_amount': 100.0,
    }
    record.assert_awaited_once_with(USER_ID, True, source='settings')


@pytest.mark.asyncio
async def test_status_reflects_the_latest_choice(client):
    with (
        patch.object(training_license, 'is_training_license_enabled', lambda: True),
        patch.object(
            training_license.TrainingLicenseService,
            'get_status',
            AsyncMock(return_value=TrainingLicenseStatus(False, True)),
        ),
    ):
        async with client:
            resp = await client.get('/api/training-license')

    assert resp.json()['opted_in'] is False
    assert resp.json()['credits_granted'] is True
