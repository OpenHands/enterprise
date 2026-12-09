import contextlib
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from openhands.app_server.user_auth import get_user_id, reject_service_account
from server.routes import training_license
from server.routes.training_license import (
    training_license_admin_router,
    training_license_router,
)
from server.services.training_license_service import (
    CreditSyncError,
    TrainingLicenseStatus,
)

USER_ID = '12345678-1234-5678-1234-567812345678'


@contextlib.contextmanager
def _program(enabled=True, offered=True, terms_accepted=True):
    service = training_license.TrainingLicenseService
    with (
        patch.object(training_license, 'is_training_license_enabled', lambda: enabled),
        patch.object(
            training_license, 'is_training_license_offered', lambda: enabled and offered
        ),
        patch.object(
            service,
            'has_accepted_current_terms',
            AsyncMock(return_value=terms_accepted),
        ),
    ):
        yield


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(training_license_router)
    app.dependency_overrides[get_user_id] = lambda: USER_ID
    app.dependency_overrides[reject_service_account] = lambda: None
    return AsyncClient(transport=ASGITransport(app=app), base_url='http://test')


@pytest.mark.asyncio
async def test_disabled_program_reports_disabled_and_rejects_changes(client):
    with _program(enabled=False):
        async with client:
            got = await client.get('/api/training-license')
            posted = await client.post('/api/training-license', json={'opted_in': True})

    assert got.status_code == 200
    assert got.json()['enabled'] is False
    assert posted.status_code == 404


@pytest.mark.asyncio
async def test_settings_change_records_the_choice(client):
    record = AsyncMock(return_value=TrainingLicenseStatus(True, True, 100.0))
    with (
        _program(),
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
async def test_settings_change_reports_credits_that_could_not_be_updated(client):
    record = AsyncMock(side_effect=CreditSyncError(USER_ID))
    with (
        _program(),
        patch.object(training_license.TrainingLicenseService, 'record_choice', record),
    ):
        async with client:
            resp = await client.post('/api/training-license', json={'opted_in': True})

    assert resp.status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('offered', 'opted_in', 'shown'),
    [(True, False, True), (False, False, False), (False, True, True)],
)
async def test_offer_is_shown_once_live_or_to_those_who_can_opt_out(
    client, offered, opted_in, shown
):
    with (
        _program(offered=offered),
        patch.object(
            training_license.TrainingLicenseService,
            'get_status',
            AsyncMock(return_value=TrainingLicenseStatus(opted_in, opted_in, 100.0)),
        ),
    ):
        async with client:
            resp = await client.get('/api/training-license')

    assert resp.json()['enabled'] is shown


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('offered', 'terms_accepted', 'opted_in', 'expected'),
    [
        (False, True, True, 404),
        (True, False, True, 403),
        (False, False, False, 200),
    ],
)
async def test_opting_in_needs_the_live_offer_and_current_terms(
    client, offered, terms_accepted, opted_in, expected
):
    record = AsyncMock(return_value=TrainingLicenseStatus(opted_in, False, 100.0))
    with (
        _program(offered=offered, terms_accepted=terms_accepted),
        patch.object(training_license.TrainingLicenseService, 'record_choice', record),
    ):
        async with client:
            resp = await client.post(
                '/api/training-license', json={'opted_in': opted_in}
            )

    assert resp.status_code == expected
    assert record.await_count == (1 if expected == 200 else 0)


@pytest.mark.asyncio
async def test_status_reflects_the_latest_choice(client):
    with (
        _program(),
        patch.object(
            training_license.TrainingLicenseService,
            'get_status',
            AsyncMock(return_value=TrainingLicenseStatus(False, True, 40.0)),
        ),
    ):
        async with client:
            resp = await client.get('/api/training-license')

    assert resp.json()['opted_in'] is False
    assert resp.json()['credits_granted'] is True
    assert resp.json()['credit_amount'] == 40.0


@pytest.fixture
def admin_client():
    app = FastAPI()
    app.include_router(training_license_admin_router)
    app.dependency_overrides[get_user_id] = lambda: USER_ID
    return AsyncClient(transport=ASGITransport(app=app), base_url='http://test')


@pytest.fixture
def super_admin():
    superadmin = MagicMock()
    superadmin.name = 'admin'
    with (
        patch(
            'server.auth.authorization.get_user_org_role',
            AsyncMock(return_value=None),
        ),
        patch(
            'server.auth.authorization.get_user_super_role',
            AsyncMock(return_value=superadmin),
        ),
    ):
        yield


@pytest.mark.asyncio
async def test_import_records_each_entry(admin_client, super_admin):
    import_opt_in = AsyncMock(side_effect=[('recorded', True), ('no_account', False)])
    with (
        _program(),
        patch.object(
            training_license.TrainingLicenseService, 'import_opt_in', import_opt_in
        ),
    ):
        async with admin_client:
            resp = await admin_client.post(
                '/api/admin/training-license/opt-ins',
                json={
                    'entries': [
                        {
                            'email': 'a@example.com',
                            'opted_in_at': '2026-12-09T10:30:00-05:00',
                        },
                        {'email': 'b@example.com'},
                    ]
                },
            )

    assert resp.status_code == 200
    assert resp.json()['results'] == [
        {'email': 'a@example.com', 'status': 'recorded', 'credits_granted': True},
        {'email': 'b@example.com', 'status': 'no_account', 'credits_granted': False},
    ]
    assert import_opt_in.await_args_list[0].args == (
        'a@example.com',
        'freetokens',
        datetime(2026, 12, 9, 15, 30),
    )
    assert import_opt_in.await_args_list[1].args == (
        'b@example.com',
        'freetokens',
        None,
    )


@pytest.mark.asyncio
async def test_import_requires_super_admin(admin_client):
    with (
        _program(),
        patch(
            'server.auth.authorization.get_user_org_role',
            AsyncMock(return_value=None),
        ),
    ):
        async with admin_client:
            resp = await admin_client.post(
                '/api/admin/training-license/opt-ins',
                json={'entries': [{'email': 'a@example.com'}]},
            )

    assert resp.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize('program', [{'enabled': False}, {'offered': False}])
async def test_import_is_unavailable_until_the_offer_is_live(
    admin_client, super_admin, program
):
    with _program(**program):
        async with admin_client:
            resp = await admin_client.post(
                '/api/admin/training-license/opt-ins',
                json={'entries': [{'email': 'a@example.com'}]},
            )

    assert resp.status_code == 404
