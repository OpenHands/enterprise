"""Route tests for an organization's own tracing backend.

Runs on the test's Postgres with the real store and audit recorder; only the
caller's role and session are stubbed.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from openhands.app_server.user_auth import get_user_id
from openhands.app_server.user_auth.user_auth import AuthType
from server.auth.saas_user_auth import SaasUserAuth
from server.routes.org_observability import (
    ALLOW_HTTP_ENV,
    org_observability_router,
)
from storage.audit_event import AuditEvent
from storage.org_observability import (
    LaminarObservabilityBackend,
    OtlpObservabilityBackend,
)
from storage.org_observability_store import get_org_observability

USER_ID = str(uuid4())
LAMINAR_KEY = 'canary-laminar-key'
HEADER_VALUE = 'canary-header-value'
OTLP_BODY = {
    'kind': 'otlp',
    'endpoint': 'https://otel.example/v1/traces',
    'protocol': 'http/protobuf',
    'headers': {'Authorization': f'Bearer {HEADER_VALUE}'},
}


@pytest.fixture
def api(monkeypatch, async_session_maker, create_org):
    for module in ('org_observability_store', 'audit_event_store', 'org_store'):
        monkeypatch.setattr(f'storage.{module}.a_session_maker', async_session_maker)
    role = MagicMock()
    role.name = 'admin'
    role_lookup = AsyncMock(return_value=role)
    monkeypatch.setattr('server.auth.authorization.get_user_org_role', role_lookup)
    monkeypatch.setattr('server.services.audit_service.get_user_org_role', role_lookup)
    monkeypatch.setattr(
        'server.auth.authorization.get_user_super_role', AsyncMock(return_value=None)
    )
    user_auth = MagicMock(spec=SaasUserAuth)
    user_auth.get_auth_type.return_value = AuthType.COOKIE
    user_auth.get_user_email = AsyncMock(return_value='alice@acme.org')
    user_auth.is_service_account.return_value = False
    monkeypatch.setattr(
        'server.services.audit_service.get_user_auth',
        AsyncMock(return_value=user_auth),
    )
    org = create_org()
    app = FastAPI()
    app.include_router(org_observability_router)
    app.dependency_overrides[get_user_id] = lambda: USER_ID
    with TestClient(app) as client:
        yield SimpleNamespace(
            client=client,
            role=role,
            org_id=org.id,
            url=f'/api/organizations/{org.id}/observability',
            session_maker=async_session_maker,
        )


async def _events(api) -> list[AuditEvent]:
    async with api.session_maker() as session:
        return list(
            (
                await session.scalars(
                    select(AuditEvent)
                    .where(AuditEvent.org_id == api.org_id)
                    .order_by(AuditEvent.id)
                )
            ).all()
        )


def _put(api, body):
    return api.client.put(api.url, json=body)


def _laminar(**overrides):
    return {'kind': 'laminar', 'project_api_key': LAMINAR_KEY, **overrides}


class TestReadAndWrite:
    def test_an_org_starts_on_the_deployment_backend(self, api):
        response = api.client.get(api.url)

        assert response.status_code == 200
        assert response.json() == {'kind': None, 'laminar': None, 'otlp': None}

    async def test_put_laminar_stores_the_key_and_never_returns_it(self, api):
        response = _put(api, _laminar(base_url='https://laminar.acme.example'))

        assert response.status_code == 200, response.text
        assert response.json()['laminar'] == {
            'base_url': 'https://laminar.acme.example',
            'force_http': False,
        }
        assert LAMINAR_KEY not in response.text
        assert LAMINAR_KEY not in api.client.get(api.url).text
        stored = await get_org_observability(api.org_id)
        assert isinstance(stored, LaminarObservabilityBackend)
        assert stored.project_api_key.get_secret_value() == LAMINAR_KEY

    async def test_put_otlp_returns_header_names_only(self, api):
        response = _put(api, OTLP_BODY)

        assert response.status_code == 200, response.text
        assert response.json()['otlp'] == {
            'endpoint': 'https://otel.example/v1/traces',
            'protocol': 'http/protobuf',
            'header_names': ['Authorization'],
        }
        assert HEADER_VALUE not in response.text
        stored = await get_org_observability(api.org_id)
        assert isinstance(stored, OtlpObservabilityBackend)
        assert stored.headers['Authorization'].get_secret_value() == (
            f'Bearer {HEADER_VALUE}'
        )

    async def test_omitted_laminar_key_keeps_the_stored_one(self, api):
        _put(api, _laminar())

        response = _put(
            api, {'kind': 'laminar', 'base_url': 'https://laminar.acme.example'}
        )

        assert response.status_code == 200, response.text
        stored = await get_org_observability(api.org_id)
        assert stored.project_api_key.get_secret_value() == LAMINAR_KEY
        assert stored.base_url == 'https://laminar.acme.example'

    async def test_laminar_key_is_required_when_none_is_stored(self, api):
        _put(api, OTLP_BODY)

        response = _put(api, {'kind': 'laminar'})

        assert response.status_code == 422
        assert isinstance(
            await get_org_observability(api.org_id), OtlpObservabilityBackend
        )

    async def test_null_header_keeps_its_value_and_omitted_headers_go(self, api):
        _put(api, {**OTLP_BODY, 'headers': {'Authorization': 'a', 'x-team': 'b'}})

        response = _put(
            api, {**OTLP_BODY, 'headers': {'Authorization': None, 'x-new': 'c'}}
        )

        assert response.status_code == 200, response.text
        stored = await get_org_observability(api.org_id)
        assert {k: v.get_secret_value() for k, v in stored.headers.items()} == {
            'Authorization': 'a',
            'x-new': 'c',
        }

    def test_null_header_without_a_stored_value(self, api):
        response = _put(api, {**OTLP_BODY, 'headers': {'Authorization': None}})

        assert response.status_code == 422

    async def test_delete_returns_to_the_deployment_backend(self, api):
        _put(api, OTLP_BODY)

        response = api.client.delete(api.url)

        assert response.status_code == 200
        assert await get_org_observability(api.org_id) is None
        assert api.client.get(api.url).json()['kind'] is None


class TestValidation:
    @pytest.mark.parametrize(
        'endpoint',
        [
            'http://otel.example',
            'ftp://otel.example',
            'https://',
            'not a url',
            'https://otel.example/\nx',
        ],
    )
    def test_endpoint_must_be_an_https_url(self, api, endpoint):
        assert _put(api, {**OTLP_BODY, 'endpoint': endpoint}).status_code == 422

    # Older Helm charts set toggles to '1'.
    @pytest.mark.parametrize('flag', ['true', '1'])
    def test_http_when_the_deployment_allows_it(self, api, monkeypatch, flag):
        monkeypatch.setenv(ALLOW_HTTP_ENV, flag)

        response = _put(
            api, {**OTLP_BODY, 'endpoint': 'http://collector.observability:4318'}
        )

        assert response.status_code == 200, response.text

    def test_laminar_base_url_is_validated(self, api):
        assert _put(api, _laminar(base_url='http://x.example')).status_code == 422

    @pytest.mark.parametrize(
        'headers',
        [
            {'bad name': 'v'},
            {'x-a': 'v', 'X-A': 'v'},
            {'x-a': ''},
            {'x-a': 'line\nbreak'},
            {f'x-{i}': 'v' for i in range(33)},
        ],
        ids=['name', 'duplicate', 'empty', 'control', 'too-many'],
    )
    def test_invalid_headers(self, api, headers):
        assert _put(api, {**OTLP_BODY, 'headers': headers}).status_code == 422

    def test_a_422_never_echoes_a_credential(self, api):
        response = _put(api, {**OTLP_BODY, 'headers': {'x-a': f'{HEADER_VALUE}\n'}})

        assert response.status_code == 422
        assert HEADER_VALUE not in response.text

    @pytest.mark.parametrize(
        'body',
        [
            {'kind': 'datadog'},
            {**OTLP_BODY, 'protocol': 'http/json'},
            {**_laminar(), 'unknown': 1},
        ],
    )
    def test_unsupported_bodies(self, api, body):
        assert _put(api, body).status_code == 422


class TestPermissions:
    @pytest.mark.parametrize('method', ['get', 'put', 'delete'])
    def test_members_cannot_read_or_change_it(self, api, method):
        api.role.name = 'member'

        response = api.client.request(
            method.upper(), api.url, json=OTLP_BODY if method == 'put' else None
        )

        assert response.status_code == 403


class TestAudit:
    async def test_put_records_what_changed_without_credentials(self, api):
        _put(api, _laminar())
        _put(api, OTLP_BODY)

        events = await _events(api)

        assert [e.action for e in events] == ['org.observability.updated'] * 2
        assert events[0].category == 'secret'
        assert events[0].target_type == 'org_observability'
        assert {c['field'] for c in events[0].changes} == {
            'kind',
            'force_http',
            'project_api_key',
        }
        switched = {c['field']: c for c in events[1].changes}
        assert switched['kind'] == {'field': 'kind', 'old': 'laminar', 'new': 'otlp'}
        assert switched['project_api_key'] == {'field': 'project_api_key'}
        assert switched['headers.Authorization'] == {'field': 'headers.Authorization'}
        for event in events:
            assert LAMINAR_KEY not in str(event.changes)
            assert HEADER_VALUE not in str(event.changes)

    async def test_delete_records_the_clear(self, api):
        _put(api, OTLP_BODY)

        api.client.delete(api.url)

        events = await _events(api)
        assert events[-1].action == 'org.observability.cleared'
        assert HEADER_VALUE not in str(events[-1].changes)

    async def test_deleting_nothing_records_nothing(self, api):
        api.client.delete(api.url)

        assert await _events(api) == []

    async def test_a_refused_change_is_recorded_as_denied(self, api):
        api.role.name = 'member'

        _put(api, OTLP_BODY)

        events = await _events(api)
        assert [(e.action, e.outcome) for e in events] == [
            ('org.observability.updated', 'denied')
        ]
