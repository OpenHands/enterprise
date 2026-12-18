"""Exercise the Super Admin policy and the Automation service read contract."""

import asyncio
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import inspect
from sqlalchemy.exc import SQLAlchemyError

from openhands.app_server.sandbox.instance_limits import instance_sandbox_limit
from openhands.app_server.user_auth import get_user_id
from openhands.app_server.utils.public_extension_policy import (
    apply_public_skill_policy,
    instance_public_skills_enabled,
)
from server.routes import instance_admin, service
from server.routes.instance_admin import instance_admin_router
from server.services.daily_sandbox_quota_service import (
    DailySandboxLimitReached,
    DailySandboxQuotaService,
)
from storage.instance_operational_settings import read_operational_settings
from storage.instance_settings import InstanceSettings

ADMIN_PATH = '/api/admin/operational-settings'
SERVICE_PATH = '/api/service/automation/runtime-policy'
DEPLOYMENT_TIMEOUTS_PATH = '/api/admin/automation-deployment-timeouts'


@pytest.fixture
def app(async_session_maker, monkeypatch):
    monkeypatch.setattr(
        'storage.instance_operational_settings.a_session_maker', async_session_maker
    )
    monkeypatch.setattr(service, 'AUTOMATIONS_SERVICE_KEY', 'synthetic-service-key')
    api = FastAPI()
    api.include_router(instance_admin_router)
    api.include_router(service.service_router)
    api.dependency_overrides[get_user_id] = lambda: None
    return api


@pytest.fixture
def admin_app(app, monkeypatch):
    actor = str(uuid4())
    app.dependency_overrides[get_user_id] = lambda: actor
    superadmin = MagicMock()
    superadmin.name = 'admin'
    monkeypatch.setattr(
        'server.auth.authorization.get_user_org_role', AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        'server.auth.authorization.get_user_super_role',
        AsyncMock(return_value=superadmin),
    )
    return app


def client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='http://test'
    )


async def test_admin_and_service_permissions(app):
    async with client(app) as http:
        assert (await http.get(ADMIN_PATH)).status_code == 401
        assert (await http.patch(ADMIN_PATH, json={})).status_code == 401
        assert (await http.get(DEPLOYMENT_TIMEOUTS_PATH)).status_code == 401
        assert (await http.get(SERVICE_PATH)).status_code == 401
        response = await http.get(
            SERVICE_PATH, headers={'X-Service-API-Key': 'ordinary-user-key'}
        )
        assert response.status_code == 401


@pytest.mark.parametrize('automation_status', [200, 404])
async def test_deployment_timeouts_use_the_configured_service(
    admin_app, monkeypatch, automation_status
):
    monkeypatch.setattr(instance_admin, 'AUTOMATION_SERVICE_URL', 'http://automation/')
    monkeypatch.setenv('AUTOMATIONS_SERVICE_KEY', 'synthetic-service-key')
    timeouts = {'default_run_duration': 420, 'max_run_duration': 1500}

    def automation(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == 'http://automation/v1/service/deployment-timeouts'
        assert request.headers['X-Service-API-Key'] == 'synthetic-service-key'
        return httpx.Response(automation_status, json=timeouts)

    async with client(admin_app) as http:
        upstream = httpx.AsyncClient(transport=httpx.MockTransport(automation))
        with monkeypatch.context() as patch:
            patch.setattr(instance_admin.httpx, 'AsyncClient', lambda **_: upstream)
            response = await http.get(DEPLOYMENT_TIMEOUTS_PATH)
        assert response.status_code == 200
        assert response.json() == (timeouts if automation_status == 200 else None)
        settings = (await http.get(ADMIN_PATH)).json()
        assert settings['default_run_duration'] is None
        assert settings['max_run_duration'] is None


async def test_admin_and_service_use_automation_wire_range(admin_app):
    async with client(admin_app) as http:
        for field in ('max_run_duration', 'default_run_duration'):
            response = await http.patch(ADMIN_PATH, json={field: 2_147_483_648})
            assert response.status_code == 422
        auth = {'X-Service-API-Key': 'synthetic-service-key'}
        for maximum in (90_000, 2_147_483_647):
            policy = {'max_run_duration': maximum, 'default_run_duration': 900}
            response = await http.patch(ADMIN_PATH, json=policy)
            assert response.status_code == 200
            response = await http.get(SERVICE_PATH, headers=auth)
            assert response.status_code == 200
            assert response.json() == policy


async def test_sparse_updates_and_service_readback(
    admin_app, async_session_maker, monkeypatch
):
    monkeypatch.setenv('OH_DAILY_SANDBOX_LIMIT', '18')
    monkeypatch.setenv('OH_PUBLIC_SKILLS_ENABLED', 'true')
    async with client(admin_app) as http:
        first, second = await asyncio.gather(
            http.patch(
                ADMIN_PATH, json={'max_run_duration': 90, 'daily_sandbox_quota': 0}
            ),
            http.patch(
                ADMIN_PATH,
                json={'concurrent_sandboxes': 3, 'allow_public_skills': False},
            ),
        )
        assert first.status_code == second.status_code == 200
        assert (
            await http.patch(ADMIN_PATH, json={'default_run_duration': 100})
        ).status_code == 422
        assert (
            await http.patch(ADMIN_PATH, json={'sandbox_cleanup_delay_seconds': 0})
        ).status_code == 422
        assert (
            await http.patch(ADMIN_PATH, json={'default_run_duration': 60})
        ).status_code == 200

        auth = {'X-Service-API-Key': 'synthetic-service-key'}
        runtime = await http.get(SERVICE_PATH, headers=auth)
        assert runtime.json() == {
            'max_run_duration': 90,
            'default_run_duration': 60,
        }
        assert await instance_sandbox_limit(10) == 3
        assert not await instance_public_skills_enabled()
        environment = {'OH_PUBLIC_SKILLS_ENABLED': 'true', 'USER_VALUE': 'keep'}
        await apply_public_skill_policy(environment)
        assert environment == {
            'OH_PUBLIC_SKILLS_ENABLED': 'false',
            'OH_PUBLIC_CATALOG_ENABLED': 'false',
            'USER_VALUE': 'keep',
        }
        async with async_session_maker() as session:
            quota = DailySandboxQuotaService(session)
            assert await quota.get_default_limit(None) == 0
            with pytest.raises(DailySandboxLimitReached):
                await quota.reserve(str(uuid4()))
        assert (
            await http.patch(ADMIN_PATH, json={'daily_sandbox_quota': -1})
        ).status_code == 200
        async with async_session_maker() as session:
            assert (
                await DailySandboxQuotaService(session).get_default_limit(None) is None
            )

        reset = await http.patch(
            ADMIN_PATH, json={'daily_sandbox_quota': None, 'allow_public_skills': None}
        )
        assert reset.status_code == 200
        assert await instance_public_skills_enabled()
        async with async_session_maker() as session:
            assert await DailySandboxQuotaService(session).get_default_limit(None) == 18


async def test_policy_read_does_not_flush_pending_row(async_session_maker):
    async with async_session_maker() as session:
        pending = InstanceSettings(
            id=1, operational_settings={'allow_public_skills': False}
        )
        session.add(pending)
        environment = {}
        await apply_public_skill_policy(environment, session)
        assert environment == {}
        assert inspect(pending).pending
        session.expunge(pending)
        await session.commit()

    async with async_session_maker() as session:
        assert await read_operational_settings(session) == {}


async def test_public_skills_lookup_error_propagates_without_changing_env(monkeypatch):
    monkeypatch.setattr(
        'storage.instance_operational_settings.read_operational_settings',
        AsyncMock(side_effect=SQLAlchemyError('synthetic read failure')),
    )
    environment = {}
    with pytest.raises(SQLAlchemyError, match='synthetic read failure'):
        await apply_public_skill_policy(environment)
    assert environment == {}
