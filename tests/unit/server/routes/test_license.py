from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from openhands.app_server.user_auth import get_user_id
from server.licensing import service as service_module
from server.licensing.config import LicenseConfig, load_license_config
from server.licensing.service import LicenseService
from server.licensing.verification import license_key_sha256
from server.routes.license import license_router
from storage.instance_settings_store import InstanceSettingsStore
from tests.unit.license_signing import (
    LICENSE_KEY,
    NOW,
    Signer,
    invalid_payload,
    offline_payload,
    valid_payload,
)

# A key shaped like the ones Customer Center issues.
SAVED_KEY = 'ohe_lic_AbCd1234' + 'x' * 24


def _service(
    signer: Signer,
    answer: dict | None,
    config_loader=None,
    check_recorder=None,
    **config,
) -> LicenseService:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=signer.sign(answer or {}))

    values = {
        'enforcement_enabled': True,
        'license_key': LICENSE_KEY,
        'license_server_url': 'https://cc.example',
        'check_interval_seconds': 1800,
    }
    values.update(config)
    return LicenseService(
        LicenseConfig(**values),
        config_loader=config_loader,
        check_recorder=check_recorder,
        http_client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ),
        clock=lambda: NOW,
    )


async def _get_status(monkeypatch, service: LicenseService) -> dict:
    monkeypatch.setattr(service_module, '_license_service', service)
    app = FastAPI()
    app.include_router(license_router)
    app.dependency_overrides[get_user_id] = lambda: 'user-1'
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url='http://test'
    ) as client:
        response = await client.get('/api/license/status')
    assert response.status_code == 200
    return response.json()


@pytest.fixture
def signer(monkeypatch) -> Signer:
    signer = Signer()
    signer.trust(monkeypatch)
    return signer


async def test_status_when_disabled(monkeypatch, signer):
    body = await _get_status(
        monkeypatch,
        _service(signer, None, enforcement_enabled=False, license_key=None),
    )

    assert body['state'] == 'disabled'
    assert body['offline'] is False
    assert body['customer_center_url'] == 'https://cc.example'


async def test_status_for_a_trial(monkeypatch, signer):
    service = _service(signer, valid_payload())
    await service.check_now()

    body = await _get_status(monkeypatch, service)

    assert body['state'] == 'valid'
    assert body['offline'] is False
    assert body['type'] == 'trial'
    assert body['license_ends_at'].startswith('2026-11-11T12:00:00')
    assert body['expires_at'].startswith('2026-11-15T12:00:00')
    assert body['reason'] is None


@pytest.mark.parametrize(
    'answer', [valid_payload(), invalid_payload()], ids=['valid_trial', 'invalid_key']
)
async def test_status_is_disabled_while_enforcement_is_off(monkeypatch, signer, answer):
    # Arrange
    service = _service(signer, answer, enforcement_enabled=False)
    await service.check_now()

    # Act
    body = await _get_status(monkeypatch, service)

    # Assert
    assert body['state'] == 'disabled'
    assert body['reason'] is None
    assert body['type'] is None
    assert body['license_ends_at'] is None
    assert body['features'] == {'sso': True, 'worklogs': True}


async def test_status_for_a_license_that_never_expires(monkeypatch, signer):
    service = _service(signer, valid_payload(type='paid', license_ends_at=None))
    await service.check_now()

    body = await _get_status(monkeypatch, service)

    assert body['state'] == 'valid'
    assert body['type'] == 'paid'
    assert body['license_ends_at'] is None


async def test_status_for_an_expired_license(monkeypatch, signer):
    service = _service(signer, invalid_payload('expired'))
    await service.check_now()

    body = await _get_status(monkeypatch, service)

    assert body['state'] == 'invalid'
    assert body['reason'] == 'expired'
    assert body['type'] is None
    assert body['license_ends_at'] is None


async def test_status_for_an_offline_license(monkeypatch, signer):
    service = _service(
        signer, None, offline_license=json.dumps(signer.sign(offline_payload()))
    )
    await service.check_now()

    body = await _get_status(monkeypatch, service)

    assert body['state'] == 'valid'
    assert body['offline'] is True
    assert body['type'] == 'paid'
    assert body['license_ends_at'].startswith('2026-12-01T12:00:00')


async def test_status_for_an_ended_offline_license(monkeypatch, signer):
    payload = offline_payload(license_ends_at=NOW - timedelta(days=1))
    service = _service(signer, None, offline_license=json.dumps(signer.sign(payload)))
    await service.check_now()

    body = await _get_status(monkeypatch, service)

    assert body['state'] == 'invalid'
    assert body['reason'] == 'expired'
    assert body['offline'] is True
    assert body['license_ends_at'].startswith('2026-10-31T12:00:00')


async def test_status_for_an_invalid_license_file(monkeypatch, signer):
    service = _service(signer, None, offline_license='not json')
    await service.check_now()

    body = await _get_status(monkeypatch, service)

    assert body['state'] == 'invalid'
    assert body['reason'] == 'invalid_license_file'
    assert body['offline'] is True
    assert body['license_ends_at'] is None


async def _get_usage(monkeypatch, service: LicenseService, session_maker) -> dict:
    monkeypatch.setattr(service_module, '_license_service', service)
    monkeypatch.setattr('server.routes.license.a_session_maker', session_maker)
    app = FastAPI()
    app.include_router(license_router)
    app.dependency_overrides[get_user_id] = lambda: 'user-1'
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url='http://test'
    ) as client:
        response = await client.get('/api/license/usage')
    assert response.status_code == 200
    return response.json()


async def test_usage_counts_users_and_orgs_against_the_license(
    monkeypatch, signer, async_session_maker, create_user, create_org
):
    service = _service(signer, valid_payload(limits={'users': 10, 'orgs': 1}))
    await service.check_now()
    for disabled in (False, True):
        # Each user gets a personal workspace, which doesn't count as an org.
        personal = create_org()
        create_user(id=personal.id, current_org_id=personal.id, is_disabled=disabled)
    create_org()

    body = await _get_usage(monkeypatch, service, async_session_maker)

    assert body['users'] == {'used': 1, 'limit': 10}
    assert body['orgs'] == {'used': 1, 'limit': 1}
    assert body['customer_center_url'] == 'https://cc.example'


async def test_usage_has_no_limit_while_enforcement_is_off(
    monkeypatch, signer, async_session_maker, create_user
):
    service = _service(signer, None, enforcement_enabled=False)
    create_user()

    body = await _get_usage(monkeypatch, service, async_session_maker)

    assert body['users'] == {'used': 1, 'limit': None}
    assert body['orgs']['limit'] is None


async def test_usage_requires_a_user(monkeypatch, signer):
    monkeypatch.setattr(
        service_module, '_license_service', _service(signer, None, license_key=None)
    )
    app = FastAPI()
    app.include_router(license_router)
    app.dependency_overrides[get_user_id] = lambda: None
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url='http://test'
    ) as client:
        response = await client.get('/api/license/usage')
    assert response.status_code == 401


async def test_status_reports_the_worklogs_feature(monkeypatch, signer):
    service = _service(signer, valid_payload(features={'sso': False, 'worklogs': True}))
    await service.check_now()

    body = await _get_status(monkeypatch, service)

    assert body['features'] == {'sso': False, 'worklogs': True}


async def test_status_reports_the_sso_feature(monkeypatch, signer):
    service = _service(signer, valid_payload(features={'sso': False}))
    await service.check_now()

    body = await _get_status(monkeypatch, service)

    assert body['features'] == {'sso': False, 'worklogs': False}


async def test_status_allows_every_feature_while_enforcement_is_off(
    monkeypatch, signer
):
    body = await _get_status(
        monkeypatch, _service(signer, None, enforcement_enabled=False)
    )

    assert body['features'] == {'sso': True, 'worklogs': True}


@pytest.fixture
def super_admin():
    role = MagicMock()
    role.name = 'admin'
    with (
        patch(
            'server.auth.authorization.get_user_org_role',
            AsyncMock(return_value=None),
        ),
        patch(
            'server.auth.authorization.get_user_super_role',
            AsyncMock(return_value=role),
        ),
    ):
        yield


@pytest.fixture
def license_app(monkeypatch, signer, async_session_maker) -> FastAPI:
    """The license routes on this test's database, with no license in the environment."""
    for name in (
        'OPENHANDS_LICENSE_KEY',
        'OPENHANDS_OFFLINE_LICENSE',
        'OPENHANDS_OFFLINE_LICENSE_FILE',
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        'storage.instance_settings_store.a_session_maker', async_session_maker
    )
    monkeypatch.setattr(
        service_module,
        '_license_service',
        _service(signer, None, enforcement_enabled=False),
    )
    app = FastAPI()
    app.include_router(license_router)
    app.dependency_overrides[get_user_id] = lambda: 'user-1'
    return app


def _identity(body: dict) -> dict:
    """Which license is set, without what it grants."""
    return {key: body[key] for key in ('source', 'kind', 'key_hint')}


def _client(app: FastAPI) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url='http://test')


@pytest.mark.usefixtures('super_admin')
async def test_no_license_is_configured_before_one_is_saved(license_app):
    # Act
    async with _client(license_app) as client:
        response = await client.get('/api/license')

    # Assert
    assert response.status_code == 200
    assert _identity(response.json()) == {
        'source': None,
        'kind': None,
        'key_hint': None,
    }


@pytest.mark.usefixtures('super_admin')
async def test_a_saved_license_key_is_the_configured_license(license_app):
    # Act
    async with _client(license_app) as client:
        saved = await client.put('/api/license', json={'license_key': SAVED_KEY})
        shown = await client.get('/api/license')

    # Assert
    expected = {'source': 'saved', 'kind': 'key', 'key_hint': 'ohe_lic_AbCd1234'}
    assert saved.status_code == 200
    assert _identity(saved.json()) == expected
    assert _identity(shown.json()) == expected


@pytest.mark.usefixtures('super_admin')
async def test_a_saved_offline_license_replaces_the_saved_key(license_app, signer):
    # Arrange
    offline_license = json.dumps(signer.sign(offline_payload()))

    # Act
    async with _client(license_app) as client:
        await client.put('/api/license', json={'license_key': SAVED_KEY})
        saved = await client.put(
            '/api/license', json={'offline_license': offline_license}
        )
        shown = await client.get('/api/license')

    # Assert
    assert saved.status_code == 200
    assert _identity(shown.json()) == {
        'source': 'saved',
        'kind': 'offline',
        'key_hint': None,
    }


@pytest.mark.usefixtures('super_admin')
async def test_an_offline_license_that_does_not_verify_is_not_saved(
    license_app, signer
):
    # Arrange
    edited = signer.sign(offline_payload())
    edited['payload'] = edited['payload'].replace('paid', 'development')

    # Act
    async with _client(license_app) as client:
        saved = await client.put(
            '/api/license', json={'offline_license': json.dumps(edited)}
        )
        shown = await client.get('/api/license')

    # Assert
    assert saved.status_code == 422
    assert shown.json()['source'] is None


@pytest.mark.usefixtures('super_admin')
async def test_text_that_is_not_a_license_key_is_not_saved(license_app):
    # Act
    async with _client(license_app) as client:
        saved = await client.put('/api/license', json={'license_key': 'not a key'})
        shown = await client.get('/api/license')

    # Assert
    assert saved.status_code == 422
    assert shown.json()['source'] is None


@pytest.mark.usefixtures('super_admin')
async def test_a_license_in_the_environment_cannot_be_replaced(
    license_app, monkeypatch
):
    # Arrange
    monkeypatch.setenv('OPENHANDS_LICENSE_KEY', 'ohe_lic_EnvKey12' + 'y' * 24)

    # Act
    async with _client(license_app) as client:
        saved = await client.put('/api/license', json={'license_key': SAVED_KEY})
        shown = await client.get('/api/license')

    # Assert
    assert saved.status_code == 409
    assert _identity(shown.json()) == {
        'source': 'environment',
        'kind': 'key',
        'key_hint': 'ohe_lic_EnvKey12',
    }


async def test_only_a_super_admin_can_save_or_read_the_license(license_app):
    # Arrange
    with (
        patch(
            'server.auth.authorization.get_user_org_role',
            AsyncMock(return_value=None),
        ),
        patch(
            'server.auth.authorization.get_user_super_role',
            AsyncMock(return_value=None),
        ),
    ):
        # Act
        async with _client(license_app) as client:
            saved = await client.put('/api/license', json={'license_key': SAVED_KEY})
            shown = await client.get('/api/license')

    # Assert
    assert saved.status_code == 403
    assert shown.status_code == 403


@pytest.mark.usefixtures('super_admin')
@pytest.mark.parametrize(
    ('enforcement_enabled', 'state_without_a_license', 'state_with_a_license'),
    [(True, 'missing_key', 'valid'), (False, 'disabled', 'disabled')],
)
async def test_a_saved_license_key_is_checked_at_once(
    license_app,
    monkeypatch,
    signer,
    enforcement_enabled,
    state_without_a_license,
    state_with_a_license,
):
    # Arrange
    monkeypatch.setenv('LICENSE_ENFORCEMENT_ENABLED', str(enforcement_enabled).lower())
    answer = valid_payload(key_sha256=license_key_sha256(SAVED_KEY))
    service = _service(
        signer,
        answer,
        config_loader=load_license_config,
        license_key=None,
        enforcement_enabled=enforcement_enabled,
    )
    monkeypatch.setattr(service_module, '_license_service', service)

    # Act
    async with _client(license_app) as client:
        before = await client.get('/api/license/status')
        await client.put('/api/license', json={'license_key': SAVED_KEY})
        after = await client.get('/api/license/status')

    # Assert
    assert before.json()['state'] == state_without_a_license
    assert after.json()['state'] == state_with_a_license


@pytest.mark.usefixtures('super_admin')
async def test_status_picks_up_a_license_saved_on_another_replica(
    license_app, monkeypatch, signer
):
    # Arrange
    monkeypatch.setenv('LICENSE_ENFORCEMENT_ENABLED', 'true')
    answer = valid_payload(key_sha256=license_key_sha256(SAVED_KEY))
    service = _service(
        signer, answer, config_loader=load_license_config, license_key=None
    )
    async with _client(license_app) as client:
        # The replica that saves has its own license service.
        await client.put('/api/license', json={'license_key': SAVED_KEY})
        monkeypatch.setattr(service_module, '_license_service', service)

        # Act
        status = await client.get('/api/license/status')

    # Assert
    assert status.json()['state'] == 'valid'


def _failing_service(signer: Signer, check_recorder=None, **config) -> LicenseService:
    """A service whose Customer Center answers 500 after the first check."""
    answers = iter([200])

    def handler(request: httpx.Request) -> httpx.Response:
        if next(answers, 500) == 200:
            return httpx.Response(200, json=signer.sign(valid_payload()))
        return httpx.Response(500)

    return LicenseService(
        LicenseConfig(
            enforcement_enabled=True,
            license_key=LICENSE_KEY,
            license_server_url='https://cc.example',
            check_interval_seconds=1800,
            **config,
        ),
        check_recorder=check_recorder,
        http_client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ),
        clock=lambda: NOW,
    )


@pytest.mark.usefixtures('super_admin')
async def test_the_license_lists_its_last_check_and_what_it_grants(
    license_app, monkeypatch, signer
):
    # Arrange
    monkeypatch.setenv('OPENHANDS_LICENSE_KEY', LICENSE_KEY)
    service = _service(
        signer,
        valid_payload(),
        check_recorder=InstanceSettingsStore.record_license_check,
    )
    await service.check_now()
    monkeypatch.setattr(service_module, '_license_service', service)

    # Act
    async with _client(license_app) as client:
        response = await client.get('/api/license')

    # Assert
    body = response.json()
    assert response.status_code == 200
    assert body['last_checked_at'].startswith('2026-11-01T12:00:00')
    assert body['last_check_succeeded'] is True
    assert body['type'] == 'trial'
    assert body['license_ends_at'].startswith('2026-11-11T12:00:00')
    assert body['features'] == {'sso': True, 'worklogs': False}
    assert body['limits'] == {
        'users': 10,
        'orgs': None,
        'conversations': 5000,
        'sandboxes': None,
    }


@pytest.mark.usefixtures('super_admin')
async def test_refresh_checks_customer_center_at_once(license_app, monkeypatch, signer):
    # Arrange
    monkeypatch.setenv('OPENHANDS_LICENSE_KEY', LICENSE_KEY)
    service = _service(
        signer,
        valid_payload(),
        check_recorder=InstanceSettingsStore.record_license_check,
    )
    monkeypatch.setattr(service_module, '_license_service', service)

    # Act
    async with _client(license_app) as client:
        response = await client.post('/api/license/refresh')

    # Assert
    body = response.json()
    assert response.status_code == 200
    assert body['last_check_succeeded'] is True
    assert body['last_checked_at'].startswith('2026-11-01T12:00:00')
    assert body['features']['sso'] is True
    assert service.status().state == 'valid'


@pytest.mark.usefixtures('super_admin')
async def test_a_failed_refresh_reports_the_failure_and_keeps_the_last_answer(
    license_app, monkeypatch, signer
):
    # Arrange
    monkeypatch.setenv('OPENHANDS_LICENSE_KEY', LICENSE_KEY)
    service = _failing_service(
        signer, check_recorder=InstanceSettingsStore.record_license_check
    )
    await service.check_now()
    monkeypatch.setattr(service_module, '_license_service', service)

    # Act
    async with _client(license_app) as client:
        response = await client.post('/api/license/refresh')

    # Assert
    body = response.json()
    assert response.status_code == 200
    assert body['last_check_succeeded'] is False
    assert body['last_checked_at'] is not None
    assert body['features'] == {'sso': True, 'worklogs': False}


@pytest.mark.usefixtures('super_admin')
async def test_an_offline_license_has_no_customer_center_check(
    license_app, monkeypatch, signer
):
    # Arrange
    contents = json.dumps(signer.sign(offline_payload()))
    monkeypatch.setenv('OPENHANDS_OFFLINE_LICENSE', contents)
    service = _service(
        signer,
        None,
        license_key=None,
        offline_license=contents,
    )
    monkeypatch.setattr(service_module, '_license_service', service)

    # Act
    async with _client(license_app) as client:
        response = await client.post('/api/license/refresh')

    # Assert
    body = response.json()
    assert response.status_code == 200
    assert body['kind'] == 'offline'
    assert body['last_checked_at'] is None
    assert body['last_check_succeeded'] is None
    assert body['type'] == 'paid'
    assert body['license_ends_at'].startswith('2026-12-01T12:00:00')


@pytest.mark.usefixtures('super_admin')
async def test_refresh_without_a_license_is_refused(license_app, monkeypatch, signer):
    # Arrange
    service = _service(
        signer, None, config_loader=load_license_config, license_key=None
    )
    monkeypatch.setattr(service_module, '_license_service', service)

    # Act
    async with _client(license_app) as client:
        response = await client.post('/api/license/refresh')

    # Assert
    assert response.status_code == 409


async def test_only_a_super_admin_can_refresh_the_license(license_app):
    # Act
    with (
        patch(
            'server.auth.authorization.get_user_org_role',
            AsyncMock(return_value=None),
        ),
        patch(
            'server.auth.authorization.get_user_super_role',
            AsyncMock(return_value=None),
        ),
    ):
        async with _client(license_app) as client:
            response = await client.post('/api/license/refresh')

    # Assert
    assert response.status_code == 403


@pytest.mark.usefixtures('super_admin')
async def test_every_replica_reports_the_last_check_any_replica_made(
    license_app, monkeypatch, signer
):
    # Arrange
    monkeypatch.setenv('OPENHANDS_LICENSE_KEY', LICENSE_KEY)
    checking_replica = _service(
        signer,
        valid_payload(),
        check_recorder=InstanceSettingsStore.record_license_check,
    )
    await checking_replica.check_now()
    # A replica that has not checked yet reads the same answer.
    other_replica = _service(signer, valid_payload())
    monkeypatch.setattr(service_module, '_license_service', other_replica)

    # Act
    async with _client(license_app) as client:
        response = await client.get('/api/license')

    # Assert
    body = response.json()
    assert body['last_checked_at'].startswith('2026-11-01T12:00:00')
    assert body['last_check_succeeded'] is True


@pytest.mark.usefixtures('super_admin')
async def test_a_failed_check_is_recorded_for_every_replica(
    license_app, monkeypatch, signer
):
    # Arrange
    monkeypatch.setenv('OPENHANDS_LICENSE_KEY', LICENSE_KEY)
    checking_replica = _failing_service(
        signer, check_recorder=InstanceSettingsStore.record_license_check
    )
    await checking_replica.check_now()
    await checking_replica.check_now()
    other_replica = _service(signer, valid_payload())
    monkeypatch.setattr(service_module, '_license_service', other_replica)

    # Act
    async with _client(license_app) as client:
        response = await client.get('/api/license')

    # Assert
    assert response.json()['last_check_succeeded'] is False


@pytest.mark.usefixtures('super_admin')
async def test_saving_a_license_clears_the_last_check_of_the_old_one(
    license_app, monkeypatch, signer
):
    # Arrange
    monkeypatch.setenv('OPENHANDS_LICENSE_KEY', LICENSE_KEY)
    await _service(
        signer,
        valid_payload(),
        check_recorder=InstanceSettingsStore.record_license_check,
    ).check_now()
    monkeypatch.delenv('OPENHANDS_LICENSE_KEY')
    await InstanceSettingsStore.save_license(license_key=SAVED_KEY)

    # Act
    record = await InstanceSettingsStore.get_license_check()

    # Assert
    assert record.checked_at is None
    assert record.succeeded is None


async def test_a_license_check_survives_a_failed_record(signer):
    # Arrange
    recorder = AsyncMock(side_effect=RuntimeError('database is down'))
    service = _service(signer, valid_payload(), check_recorder=recorder)

    # Act
    status = await service.check_now()

    # Assert
    assert status.state == 'valid'
    recorder.assert_awaited_once_with(NOW, True)


@pytest.mark.usefixtures('super_admin')
async def test_refresh_shows_the_check_it_ran_not_an_older_stored_one(
    license_app, monkeypatch, signer
):
    # Arrange
    monkeypatch.setenv('OPENHANDS_LICENSE_KEY', LICENSE_KEY)
    await InstanceSettingsStore.record_license_check(NOW - timedelta(days=3), False)
    service = _service(
        signer,
        valid_payload(),
        check_recorder=InstanceSettingsStore.record_license_check,
    )
    monkeypatch.setattr(service_module, '_license_service', service)

    # Act
    async with _client(license_app) as client:
        response = await client.post('/api/license/refresh')

    # Assert
    body = response.json()
    assert body['last_checked_at'].startswith('2026-11-01T12:00:00')
    assert body['last_check_succeeded'] is True
    assert body['last_check_recorded'] is True


@pytest.mark.usefixtures('super_admin')
async def test_refresh_reports_a_check_the_database_could_not_save(
    license_app, monkeypatch, signer
):
    # Arrange
    monkeypatch.setenv('OPENHANDS_LICENSE_KEY', LICENSE_KEY)
    await InstanceSettingsStore.record_license_check(NOW - timedelta(days=3), False)
    service = _service(
        signer,
        valid_payload(),
        check_recorder=AsyncMock(side_effect=RuntimeError('database is down')),
    )
    monkeypatch.setattr(service_module, '_license_service', service)

    # Act
    async with _client(license_app) as client:
        response = await client.post('/api/license/refresh')

    # Assert
    body = response.json()
    assert response.status_code == 200
    assert body['last_checked_at'].startswith('2026-11-01T12:00:00')
    assert body['last_check_succeeded'] is True
    assert body['last_check_recorded'] is False
    assert body['features'] == {'sso': True, 'worklogs': False}


@pytest.mark.usefixtures('super_admin')
async def test_a_failed_check_that_could_not_be_saved_still_shows_the_failure(
    license_app, monkeypatch, signer
):
    # Arrange
    monkeypatch.setenv('OPENHANDS_LICENSE_KEY', LICENSE_KEY)
    service = _failing_service(
        signer, check_recorder=AsyncMock(side_effect=RuntimeError('database is down'))
    )
    await service.check_now()
    monkeypatch.setattr(service_module, '_license_service', service)

    # Act
    async with _client(license_app) as client:
        response = await client.post('/api/license/refresh')

    # Assert
    body = response.json()
    assert body['last_check_succeeded'] is False
    assert body['last_check_recorded'] is False


@pytest.mark.usefixtures('super_admin')
async def test_reading_the_license_does_not_report_whether_a_check_was_saved(
    license_app, monkeypatch, signer
):
    # Arrange
    monkeypatch.setenv('OPENHANDS_LICENSE_KEY', LICENSE_KEY)
    service = _service(
        signer,
        valid_payload(),
        check_recorder=InstanceSettingsStore.record_license_check,
    )
    await service.check_now()
    monkeypatch.setattr(service_module, '_license_service', service)

    # Act
    async with _client(license_app) as client:
        response = await client.get('/api/license')

    # Assert
    assert response.json()['last_check_recorded'] is None


@pytest.fixture
def usage_report_run():
    """The usage report's send, which would call Customer Center and count rows."""
    with patch('server.routes.license.usage_report.run', new_callable=AsyncMock) as run:
        yield run


@pytest.mark.usefixtures('super_admin')
async def test_saving_a_valid_license_key_sends_the_first_usage_report(
    license_app, monkeypatch, signer, usage_report_run
):
    # Arrange
    service = _service(
        signer,
        valid_payload(key_sha256=license_key_sha256(SAVED_KEY)),
        config_loader=load_license_config,
        license_key=None,
    )
    monkeypatch.setattr(service_module, '_license_service', service)

    # Act
    async with _client(license_app) as client:
        response = await client.put('/api/license', json={'license_key': SAVED_KEY})

    # Assert
    assert response.status_code == 200
    usage_report_run.assert_awaited_once()


@pytest.mark.usefixtures('super_admin')
async def test_saving_an_invalid_license_key_sends_no_usage_report(
    license_app, monkeypatch, signer, usage_report_run
):
    # Arrange
    service = _service(
        signer,
        invalid_payload('invalid_key', key_sha256=license_key_sha256(SAVED_KEY)),
        config_loader=load_license_config,
        license_key=None,
    )
    monkeypatch.setattr(service_module, '_license_service', service)

    # Act
    async with _client(license_app) as client:
        response = await client.put('/api/license', json={'license_key': SAVED_KEY})

    # Assert
    assert response.status_code == 200
    assert response.json()['invalid_reason'] == 'invalid_key'
    usage_report_run.assert_not_awaited()


@pytest.mark.usefixtures('super_admin')
async def test_saving_a_license_key_when_customer_center_is_down_sends_no_usage_report(
    license_app, monkeypatch, signer, usage_report_run
):
    # Arrange
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    service = LicenseService(
        LicenseConfig(
            enforcement_enabled=False,
            license_key=None,
            license_server_url='https://cc.example',
            check_interval_seconds=1800,
        ),
        config_loader=load_license_config,
        check_recorder=InstanceSettingsStore.record_license_check,
        http_client_factory=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ),
        clock=lambda: NOW,
    )
    monkeypatch.setattr(service_module, '_license_service', service)

    # Act
    async with _client(license_app) as client:
        response = await client.put('/api/license', json={'license_key': SAVED_KEY})

    # Assert
    body = response.json()
    assert response.status_code == 200
    assert body['last_check_succeeded'] is False
    assert body['invalid_reason'] is None
    usage_report_run.assert_not_awaited()


@pytest.mark.usefixtures('super_admin')
async def test_saving_an_offline_license_sends_no_usage_report(
    license_app, monkeypatch, signer, usage_report_run
):
    # Arrange
    service = _service(
        signer,
        None,
        config_loader=load_license_config,
        license_key=None,
    )
    monkeypatch.setattr(service_module, '_license_service', service)
    offline = json.dumps(signer.sign(offline_payload()))

    # Act
    async with _client(license_app) as client:
        response = await client.put('/api/license', json={'offline_license': offline})

    # Assert
    assert response.status_code == 200
    usage_report_run.assert_not_awaited()


@pytest.mark.usefixtures('super_admin')
async def test_refresh_sends_a_usage_report_for_a_license_set_in_the_environment(
    license_app, monkeypatch, signer, usage_report_run
):
    # Arrange
    monkeypatch.setenv('OPENHANDS_LICENSE_KEY', LICENSE_KEY)
    monkeypatch.setattr(
        service_module, '_license_service', _service(signer, valid_payload())
    )

    # Act
    async with _client(license_app) as client:
        response = await client.post('/api/license/refresh')

    # Assert
    assert response.status_code == 200
    usage_report_run.assert_awaited_once()


@pytest.mark.usefixtures('super_admin')
async def test_a_failed_refresh_sends_no_usage_report(
    license_app, monkeypatch, signer, usage_report_run
):
    # Arrange
    monkeypatch.setenv('OPENHANDS_LICENSE_KEY', LICENSE_KEY)
    service = _failing_service(signer)
    await service.check_now()
    monkeypatch.setattr(service_module, '_license_service', service)

    # Act
    async with _client(license_app) as client:
        response = await client.post('/api/license/refresh')

    # Assert
    assert response.json()['last_check_succeeded'] is False
    usage_report_run.assert_not_awaited()


@pytest.mark.usefixtures('super_admin')
async def test_a_usage_report_that_raises_does_not_fail_the_request(
    license_app, monkeypatch, signer, usage_report_run
):
    # Arrange
    usage_report_run.side_effect = RuntimeError('boom')
    monkeypatch.setenv('OPENHANDS_LICENSE_KEY', LICENSE_KEY)
    monkeypatch.setattr(
        service_module, '_license_service', _service(signer, valid_payload())
    )

    # Act
    async with _client(license_app) as client:
        response = await client.post('/api/license/refresh')

    # Assert
    assert response.status_code == 200
    assert response.json()['last_check_succeeded'] is True


@pytest.mark.usefixtures('super_admin')
async def test_reading_the_license_sends_no_usage_report(
    license_app, monkeypatch, signer, usage_report_run
):
    # Arrange
    monkeypatch.setenv('OPENHANDS_LICENSE_KEY', LICENSE_KEY)
    service = _service(signer, valid_payload())
    await service.check_now()
    monkeypatch.setattr(service_module, '_license_service', service)

    # Act
    async with _client(license_app) as client:
        await client.get('/api/license')

    # Assert
    usage_report_run.assert_not_awaited()
