"""The organization audit log through HTTP and real PostgreSQL storage.

Org secrets, API keys, LLM keys and service accounts are changed through their
own routes and the result is read back from
``GET /api/organizations/{org_id}/audit-events``, so every test checks what an
Admin opening the audit log would see. The retention is set through
``/api/admin/audit-log-retention`` and enforced by the maintenance run.
"""

import json
import logging
from datetime import UTC, datetime, timedelta
from io import StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import event, select, text

import run_maintenance_tasks
from openhands.app_server.services.jwt_service import JwtService
from openhands.app_server.settings.settings_models import Settings
from openhands.app_server.user_auth import get_user_id
from openhands.app_server.user_auth.user_auth import AuthType
from openhands.app_server.utils.encryption_key import EncryptionKey
from server.auth.saas_user_auth import SaasUserAuth
from server.logger import setup_json_logger
from server.maintenance_task_processor import (
    audit_event_retention_processor,
    managed_llm_key_ownership_processor,
    worklog_orphan_purge_processor,
)
from server.middleware import RequestIdMiddleware
from server.routes import audit_events
from server.routes.api_keys import api_router
from server.routes.oauth_device import oauth_device_router
from server.routes.org_secrets import org_secrets_router
from server.routes.service_accounts import service_accounts_router
from server.services.admin_user_lifecycle_service import AdminUserLifecycleService
from server.services.feature_flag_service import feature_flag_service
from storage.audit_event import AuditEvent
from storage.audit_event_store import AuditEventStore
from storage.org_member import OrgMember
from storage.org_secrets_store import OrgSecretsStore
from storage.role import Role
from storage.saas_settings_store import ManagedLlmKeyRotation, ManagedLlmKeyStatus

USER_ID = str(uuid4())
RETENTION_URL = '/api/admin/audit-log-retention'
SECRET_VALUE = 'canary-secret-value'
DESCRIPTION = 'canary-description'
HOSTS = ['api.example.com', 'files.example.com']


@pytest.fixture
async def audit(monkeypatch, async_session_maker, create_org):
    """An org whose Admin signs in with a browser session, the audit log on."""
    for module in (
        'org_secrets_store',
        'audit_event_store',
        'org_store',
        'instance_settings_store',
    ):
        monkeypatch.setattr(f'storage.{module}.a_session_maker', async_session_maker)
    jwt = JwtService(
        keys=[EncryptionKey(kid='test', key=SecretStr('test-key'), active=True)]
    )
    monkeypatch.setattr(
        OrgSecretsStore,
        'get_instance',
        AsyncMock(side_effect=lambda org_id: OrgSecretsStore(org_id, jwt)),
    )
    org = create_org()
    role = MagicMock()
    role.name = 'admin'
    role_lookup = AsyncMock(return_value=role)
    monkeypatch.setattr('server.auth.authorization.get_user_org_role', role_lookup)
    monkeypatch.setattr('server.services.audit_service.get_user_org_role', role_lookup)
    super_role = AsyncMock(return_value=None)
    monkeypatch.setattr('server.auth.authorization.get_user_super_role', super_role)
    user_auth = MagicMock(spec=SaasUserAuth)
    user_auth.get_auth_type.return_value = AuthType.COOKIE
    user_auth.get_user_email = AsyncMock(return_value='alice@acme.org')
    user_auth.is_service_account.return_value = False
    monkeypatch.setattr(
        'server.services.audit_service.get_user_auth',
        AsyncMock(return_value=user_auth),
    )
    flag = AsyncMock(return_value=True)
    monkeypatch.setattr(audit_events.feature_flag_service, 'resolve', flag)
    app = FastAPI()
    app.include_router(org_secrets_router)
    app.include_router(audit_events.audit_events_router)
    app.include_router(audit_events.audit_log_retention_router)
    # As in saas_server: every request gets an ID.
    app.add_middleware(RequestIdMiddleware)
    app.dependency_overrides[get_user_id] = lambda: USER_ID
    with TestClient(app, headers={'User-Agent': 'audit-test/1.0'}) as client:
        yield SimpleNamespace(
            client=client,
            role=role,
            super_role=super_role,
            user_auth=user_auth,
            flag=flag,
            session_maker=async_session_maker,
            org_id=org.id,
            base=f'/api/organizations/{org.id}',
        )


@pytest.fixture
def maintenance_run(session_maker, monkeypatch):
    """The maintenance job on this test's database, with only the purge queued."""
    for module in (run_maintenance_tasks, audit_event_retention_processor):
        monkeypatch.setattr(module, 'session_maker', session_maker)
    # The run's other tasks are not part of these tests.
    monkeypatch.setattr(
        managed_llm_key_ownership_processor,
        'enqueue_managed_llm_key_ownership_tasks',
        lambda: 0,
    )
    monkeypatch.setattr(
        worklog_orphan_purge_processor,
        'enqueue_worklog_orphan_purge_task',
        lambda: False,
    )
    return run_maintenance_tasks.main


@pytest.fixture
def audit_stream(caplog):
    """Lines of the audit stdout stream, whose logger does not propagate."""
    logger = logging.getLogger('audit')
    logger.addHandler(caplog.handler)
    yield caplog
    logger.removeHandler(caplog.handler)


@pytest.fixture
def secret_proxy(monkeypatch):
    """The secret proxy runs and the organization may use proxy delivery."""
    monkeypatch.setenv('SECRET_PROXY_ENABLED', 'true')
    monkeypatch.setenv('SECRET_PROXY_CONTROL_TOKEN', 'test-control-token')
    monkeypatch.setattr(
        feature_flag_service, 'is_org_allowlisted', AsyncMock(return_value=True)
    )


def _create_secret(audit, name='STRIPE_KEY', description=None, proxy_hosts=None):
    body = {'name': name, 'value': SECRET_VALUE, 'description': description}
    if proxy_hosts:
        body |= {'delivery': 'proxy', 'proxy_hosts': proxy_hosts}
    response = audit.client.post(f'{audit.base}/secrets', json=body)
    assert response.status_code == 201, response.text


def _set_proxy_hosts(audit, name, proxy_hosts):
    response = audit.client.put(
        f'{audit.base}/secrets/{name}/delivery',
        json={'delivery': 'proxy', 'proxy_hosts': proxy_hosts},
    )
    assert response.status_code == 200, response.text


def _replace_value(audit, name, value, request_id=None, proxy_hosts=None):
    url = f'{audit.base}/secrets/{name}'
    payload = {
        'value': value,
        'expected_version': audit.client.get(f'{url}/version').json()['version'],
        'request_id': request_id or str(uuid4()),
    }
    if proxy_hosts:
        payload['proxy_hosts'] = proxy_hosts
    return payload, audit.client.put(f'{url}/value', json=payload)


def _events(audit):
    """The org's audit events, newest first."""
    response = audit.client.get(f'{audit.base}/audit-events')
    assert response.status_code == 200, response.text
    return response.json()['items']


def _request_as_member(audit, method, path, **kwargs):
    """Send one request as a Member; the Admin role is back to read the log."""
    audit.role.name = 'member'
    try:
        return audit.client.request(method, f'{audit.base}{path}', **kwargs)
    finally:
        audit.role.name = 'admin'


def _actions(audit):
    return [event['action'] for event in _events(audit)]


def _target_names(audit):
    return [event['target_name'] for event in _events(audit)]


def _sign_in_as_super_admin(audit):
    superadmin = MagicMock()
    superadmin.name = 'admin'
    audit.super_role.return_value = superadmin


async def _stored_events(audit):
    """Every audit event in the table, instance-wide ones included."""
    async with audit.session_maker() as session:
        return (await session.scalars(select(AuditEvent))).all()


async def _record_event_aged(audit, days, target_name):
    await AuditEventStore.insert(
        {
            'event_id': uuid4(),
            'occurred_at': datetime.now(UTC) - timedelta(days=days),
            'action': 'org.secret.created',
            'category': 'secret',
            'outcome': 'success',
            'org_id': audit.org_id,
            'actor_type': 'user',
            'target_name': target_name,
            'source': 'app',
        }
    )


@pytest.mark.asyncio
async def test_creating_a_secret_records_who_did_it_and_from_where(audit):
    # Act
    _create_secret(audit)

    # Assert
    (event,) = _events(audit)
    del event['event_id'], event['occurred_at'], event['request_id']
    assert event == {
        'action': 'org.secret.created',
        'category': 'secret',
        'outcome': 'success',
        'actor_type': 'user',
        'actor_user_id': USER_ID,
        'actor_email': 'alice@acme.org',
        'actor_role': 'admin',
        'auth_method': 'session',
        'target_type': 'org_secret',
        'target_id': 'STRIPE_KEY',
        'target_name': 'STRIPE_KEY',
        'changes': [{'field': 'delivery', 'old': None, 'new': 'direct'}],
        'metadata': {},
        'ip': 'testclient',
        'user_agent': 'audit-test/1.0',
        'source': 'app',
    }


@pytest.mark.asyncio
async def test_creating_a_proxy_secret_records_its_approved_hosts(audit, secret_proxy):
    # Act
    _create_secret(audit, proxy_hosts=HOSTS)

    # Assert
    (event,) = _events(audit)
    assert event['changes'] == [
        {'field': 'delivery', 'old': None, 'new': 'proxy'},
        {'field': 'proxy_hosts', 'old': [], 'new': HOSTS},
    ]


@pytest.mark.asyncio
async def test_editing_a_secret_records_what_changed(audit):
    # Arrange
    _create_secret(audit, description=DESCRIPTION)

    # Act
    audit.client.put(
        f'{audit.base}/secrets/STRIPE_KEY',
        json={'name': 'STRIPE_LIVE_KEY', 'description': 'rotated quarterly'},
    )

    # Assert
    event = _events(audit)[0]
    assert event['action'] == 'org.secret.updated'
    assert event['target_name'] == 'STRIPE_LIVE_KEY'
    assert event['changes'] == [
        {'field': 'name', 'old': 'STRIPE_KEY', 'new': 'STRIPE_LIVE_KEY'},
        {'field': 'description'},
    ]


@pytest.mark.asyncio
async def test_saving_a_secret_unchanged_records_nothing(audit):
    # Arrange
    _create_secret(audit, description=DESCRIPTION)

    # Act: what the settings form sends when only the value field was touched.
    response = audit.client.put(
        f'{audit.base}/secrets/STRIPE_KEY',
        json={'name': 'STRIPE_KEY', 'description': DESCRIPTION},
    )

    # Assert
    assert response.status_code == 200
    assert _actions(audit) == ['org.secret.created']


@pytest.mark.asyncio
async def test_switching_a_secret_to_proxy_delivery_records_the_approved_hosts(
    audit, secret_proxy
):
    # Arrange
    _create_secret(audit)

    # Act
    _set_proxy_hosts(audit, 'STRIPE_KEY', HOSTS)

    # Assert
    event = _events(audit)[0]
    assert event['action'] == 'org.secret.updated'
    assert event['target_name'] == 'STRIPE_KEY'
    assert event['changes'] == [
        {'field': 'delivery', 'old': 'direct', 'new': 'proxy'},
        {'field': 'proxy_hosts', 'old': [], 'new': HOSTS},
    ]


@pytest.mark.asyncio
async def test_removing_an_approved_host_records_the_old_and_new_hosts(
    audit, secret_proxy
):
    # Arrange
    _create_secret(audit, proxy_hosts=HOSTS)

    # Act
    _set_proxy_hosts(audit, 'STRIPE_KEY', ['api.example.com'])

    # Assert
    event = _events(audit)[0]
    assert event['action'] == 'org.secret.updated'
    assert event['changes'] == [
        {'field': 'proxy_hosts', 'old': HOSTS, 'new': ['api.example.com']}
    ]


@pytest.mark.asyncio
async def test_saving_the_delivery_unchanged_records_nothing(audit, secret_proxy):
    # Arrange
    _create_secret(audit, proxy_hosts=HOSTS)

    # Act: the stored hosts again. Their order has no meaning.
    _set_proxy_hosts(audit, 'STRIPE_KEY', HOSTS[::-1])

    # Assert
    assert _actions(audit) == ['org.secret.created']


@pytest.mark.asyncio
async def test_replacing_a_value_records_the_version_change(audit):
    # Arrange
    _create_secret(audit)

    # Act
    payload, response = _replace_value(audit, 'STRIPE_KEY', 'next-value')

    # Assert
    event = _events(audit)[0]
    assert event['action'] == 'org.secret.value_replaced'
    assert event['changes'] == [
        {
            'field': 'value_version',
            'old': payload['expected_version'],
            'new': response.json()['version'],
        }
    ]


@pytest.mark.asyncio
async def test_replacing_a_value_with_a_new_host_records_the_host_change(
    audit, secret_proxy
):
    # Arrange
    _create_secret(audit, proxy_hosts=['api.example.com'])

    # Act
    payload, response = _replace_value(
        audit, 'STRIPE_KEY', 'next-value', proxy_hosts=HOSTS
    )

    # Assert
    event = _events(audit)[0]
    assert event['action'] == 'org.secret.value_replaced'
    assert event['changes'] == [
        {
            'field': 'value_version',
            'old': payload['expected_version'],
            'new': response.json()['version'],
        },
        {'field': 'proxy_hosts', 'old': ['api.example.com'], 'new': HOSTS},
    ]


@pytest.mark.asyncio
async def test_replacing_a_value_with_the_stored_hosts_records_only_the_version(
    audit, secret_proxy
):
    # Arrange
    _create_secret(audit, proxy_hosts=HOSTS)

    # Act: the settings form sends the hosts with every new value.
    _replace_value(audit, 'STRIPE_KEY', 'next-value', proxy_hosts=HOSTS)

    # Assert
    event = _events(audit)[0]
    assert [change['field'] for change in event['changes']] == ['value_version']


@pytest.mark.asyncio
async def test_a_retried_value_replacement_is_recorded_once(audit):
    # Arrange
    _create_secret(audit)
    payload, _ = _replace_value(audit, 'STRIPE_KEY', 'next-value')

    # Act: the same request again, as after a lost response.
    retry = audit.client.put(f'{audit.base}/secrets/STRIPE_KEY/value', json=payload)

    # Assert
    assert retry.status_code == 200
    assert _actions(audit) == ['org.secret.value_replaced', 'org.secret.created']


@pytest.mark.asyncio
async def test_deleting_a_secret_is_recorded(audit):
    # Arrange
    _create_secret(audit)

    # Act
    audit.client.delete(f'{audit.base}/secrets/STRIPE_KEY')

    # Assert
    event = _events(audit)[0]
    assert event['action'] == 'org.secret.deleted'
    assert event['target_name'] == 'STRIPE_KEY'


@pytest.mark.asyncio
async def test_a_change_made_with_an_api_key_records_which_key(audit):
    # Arrange
    audit.user_auth.get_auth_type.return_value = AuthType.BEARER
    audit.user_auth.api_key_id = 7
    audit.user_auth.api_key_name = 'ci-deploy'

    # Act
    _create_secret(audit)

    # Assert
    (event,) = _events(audit)
    assert event['auth_method'] == 'api_key'
    assert event['metadata'] == {'api_key_id': 7, 'api_key_name': 'ci-deploy'}


@pytest.mark.asyncio
async def test_secret_values_and_descriptions_are_never_recorded(
    audit, audit_stream, secret_proxy
):
    # Arrange
    audit_stream.set_level(logging.DEBUG)

    # Act
    _create_secret(audit, description=DESCRIPTION)
    audit.client.put(
        f'{audit.base}/secrets/STRIPE_KEY', json={'description': f'new {DESCRIPTION}'}
    )
    _replace_value(audit, 'STRIPE_KEY', f'new {SECRET_VALUE}', proxy_hosts=HOSTS)

    # Assert: the table, the API and the log stream each hold the events, and
    # none of them holds a value or a description.
    async with audit.session_maker() as session:
        rows = await session.scalars(
            text('SELECT row_to_json(event)::text FROM audit_event event')
        )
        stored = ''.join(rows)
    listed = json.dumps(_events(audit))
    logged = json.dumps([vars(line) for line in audit_stream.records], default=str)
    for recorded in (stored, listed, logged):
        assert 'org.secret.value_replaced' in recorded
        assert SECRET_VALUE not in recorded
        assert DESCRIPTION not in recorded


@pytest.mark.asyncio
async def test_each_change_is_also_written_to_the_audit_stream(audit, audit_stream):
    # Act
    _create_secret(audit)

    # Assert
    (line,) = [record for record in audit_stream.records if record.name == 'audit']
    assert line.levelno == logging.INFO
    assert line.log_type == 'audit'
    assert (line.action, line.target_name) == ('org.secret.created', 'STRIPE_KEY')


@pytest.mark.asyncio
async def test_an_event_and_the_log_lines_of_its_request_share_a_request_id(
    audit, audit_stream
):
    # Arrange: the sign-in lookup logs while the request is handled, through a
    # logger set up like the application's.
    logged = StringIO()
    application_logger = logging.Logger('application')
    setup_json_logger(application_logger, 'INFO', _out=logged)

    async def get_user_email():
        application_logger.info('Looking up the email')
        return 'alice@acme.org'

    audit.user_auth.get_user_email = get_user_email

    # Act
    _create_secret(audit)

    # Assert
    (event,) = _events(audit)
    (stream_line,) = [line for line in audit_stream.records if line.name == 'audit']
    application_line = json.loads(logged.getvalue())
    assert event['request_id']
    assert application_line['request_id'] == event['request_id']
    assert stream_line.request_id == event['request_id']


@pytest.mark.asyncio
async def test_each_request_has_its_own_request_id(audit):
    # Act
    _create_secret(audit, name='STRIPE_KEY')
    _create_secret(audit, name='API_TOKEN')

    # Assert
    first, second = (event['request_id'] for event in _events(audit))
    assert first != second


@pytest.mark.asyncio
async def test_a_request_id_sent_by_the_client_is_not_used(audit):
    # Act
    audit.client.post(
        f'{audit.base}/secrets',
        json={'name': 'STRIPE_KEY', 'value': SECRET_VALUE},
        headers={'X-Request-ID': 'chosen-by-the-client'},
    )

    # Assert
    (event,) = _events(audit)
    assert event['request_id'] not in (None, 'chosen-by-the-client')


@pytest.mark.asyncio
async def test_a_failed_audit_write_does_not_fail_the_change(audit, monkeypatch):
    # Arrange
    monkeypatch.setattr(
        'storage.audit_event_store.AuditEventStore.insert',
        AsyncMock(side_effect=RuntimeError('database unavailable')),
    )

    # Act
    response = audit.client.post(
        f'{audit.base}/secrets', json={'name': 'STRIPE_KEY', 'value': SECRET_VALUE}
    )

    # Assert
    assert response.status_code == 201


@pytest.mark.asyncio
async def test_a_member_who_tries_to_create_a_secret_is_recorded_as_denied(audit):
    # Act
    response = _request_as_member(
        audit, 'POST', '/secrets', json={'name': 'STRIPE_KEY', 'value': SECRET_VALUE}
    )

    # Assert
    assert response.status_code == 403
    (event,) = _events(audit)
    assert (event['action'], event['outcome']) == ('org.secret.created', 'denied')
    assert (event['actor_email'], event['actor_role']) == ('alice@acme.org', 'member')
    assert event['ip'] == 'testclient'
    assert (event['target_type'], event['target_name']) == ('org_secret', None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('method', 'path', 'body', 'action'),
    [
        (
            'PUT',
            '/secrets/STRIPE_KEY',
            {'description': 'rotated quarterly'},
            'org.secret.updated',
        ),
        (
            'PUT',
            '/secrets/STRIPE_KEY/value',
            {
                'value': 'next-value',
                'expected_version': str(uuid4()),
                'request_id': str(uuid4()),
            },
            'org.secret.value_replaced',
        ),
        ('DELETE', '/secrets/STRIPE_KEY', None, 'org.secret.deleted'),
    ],
)
async def test_a_denied_change_to_a_secret_names_the_secret(
    audit, method, path, body, action
):
    # Act
    response = _request_as_member(audit, method, path, json=body)

    # Assert
    assert response.status_code == 403
    (event,) = _events(audit)
    assert (event['action'], event['outcome']) == (action, 'denied')
    assert event['target_name'] == 'STRIPE_KEY'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('name', 'status_code'),
    # A name that is taken is refused by the route, an invalid one before it.
    [('STRIPE_KEY', 409), ('NOT A NAME', 422)],
)
async def test_a_change_that_fails_is_recorded_as_a_failure(audit, name, status_code):
    # Arrange
    _create_secret(audit)

    # Act
    response = audit.client.post(
        f'{audit.base}/secrets', json={'name': name, 'value': SECRET_VALUE}
    )

    # Assert
    assert response.status_code == status_code
    event = _events(audit)[0]
    assert (event['action'], event['outcome']) == ('org.secret.created', 'failure')


@pytest.mark.asyncio
async def test_denied_and_failed_attempts_never_record_the_request(audit, audit_stream):
    # Arrange
    audit_stream.set_level(logging.DEBUG)
    body = {'name': 'ATTEMPTED_KEY', 'value': SECRET_VALUE, 'description': DESCRIPTION}

    # Act: refused for a Member, then rejected for the Admin.
    _request_as_member(audit, 'POST', '/secrets', json=body)
    audit.client.post(f'{audit.base}/secrets', json={**body, 'value': [SECRET_VALUE]})

    # Assert: the table, the API and the log stream each hold both events, and
    # none of them holds anything the requests carried.
    async with audit.session_maker() as session:
        rows = await session.scalars(
            text('SELECT row_to_json(event)::text FROM audit_event event')
        )
        stored = ''.join(rows)
    listed = json.dumps(_events(audit))
    logged = json.dumps([vars(line) for line in audit_stream.records], default=str)
    for recorded in (stored, listed, logged):
        assert 'denied' in recorded and 'failure' in recorded
        for sent in body.values():
            assert sent not in recorded


@pytest.mark.asyncio
async def test_events_are_listed_newest_first_one_page_at_a_time(audit):
    # Arrange
    for name in ('FIRST_KEY', 'SECOND_KEY', 'THIRD_KEY'):
        _create_secret(audit, name)
    url = f'{audit.base}/audit-events'

    # Act
    first = audit.client.get(url, params={'limit': 2}).json()
    second = audit.client.get(
        url, params={'limit': 2, 'page_id': first['next_page_id']}
    ).json()

    # Assert
    assert [event['target_name'] for event in first['items']] == [
        'THIRD_KEY',
        'SECOND_KEY',
    ]
    assert [event['target_name'] for event in second['items']] == ['FIRST_KEY']
    assert second['next_page_id'] is None


@pytest.mark.asyncio
async def test_a_malformed_page_id_is_rejected(audit):
    # Act
    response = audit.client.get(
        f'{audit.base}/audit-events', params={'page_id': 'not-a-page'}
    )

    # Assert
    assert response.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('role', 'status_code'), [('owner', 200), ('admin', 200), ('member', 403)]
)
async def test_only_owners_and_admins_can_read_the_audit_log(audit, role, status_code):
    # Arrange
    audit.role.name = role

    # Act
    response = audit.client.get(f'{audit.base}/audit-events')

    # Assert
    assert response.status_code == status_code


@pytest.mark.asyncio
async def test_events_of_another_organization_are_not_listed(audit, create_org):
    # Arrange
    _create_secret(audit)
    other_org = create_org()

    # Act
    response = audit.client.get(f'/api/organizations/{other_org.id}/audit-events')

    # Assert
    assert response.json() == {'items': [], 'next_page_id': None}


@pytest.mark.asyncio
async def test_the_audit_log_cannot_be_read_while_it_is_turned_off(audit):
    # Arrange
    audit.flag.return_value = False

    # Act
    response = audit.client.get(f'{audit.base}/audit-events')

    # Assert
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_changes_are_recorded_while_the_audit_log_is_turned_off(audit):
    # Arrange
    audit.flag.return_value = False

    # Act
    _create_secret(audit)

    # Assert
    audit.flag.return_value = True
    assert _actions(audit) == ['org.secret.created']


@pytest.mark.asyncio
async def test_events_are_kept_for_365_days_unless_a_super_admin_changes_it(audit):
    # Act
    response = audit.client.get(RETENTION_URL)

    # Assert
    assert response.status_code == 200
    assert response.json() == {'retention_days': 365}


@pytest.mark.asyncio
async def test_the_retention_cannot_be_read_without_signing_in(audit):
    # Arrange
    audit.client.app.dependency_overrides[get_user_id] = lambda: None

    # Act
    response = audit.client.get(RETENTION_URL)

    # Assert
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_a_super_admin_changes_how_long_events_are_kept(audit):
    # Arrange
    _sign_in_as_super_admin(audit)

    # Act
    response = audit.client.put(RETENTION_URL, json={'retention_days': 30})

    # Assert
    assert response.status_code == 200
    assert audit.client.get(RETENTION_URL).json() == {'retention_days': 30}


@pytest.mark.asyncio
async def test_only_a_super_admin_can_change_the_retention(audit):
    # Act: the signed-in user is an org Admin with no instance role.
    response = audit.client.put(RETENTION_URL, json={'retention_days': 30})

    # Assert
    assert response.status_code == 403
    assert audit.client.get(RETENTION_URL).json() == {'retention_days': 365}


@pytest.mark.asyncio
@pytest.mark.parametrize('retention_days', [0, 3651])
async def test_a_retention_outside_1_to_3650_days_is_rejected(audit, retention_days):
    # Arrange
    _sign_in_as_super_admin(audit)

    # Act
    response = audit.client.put(RETENTION_URL, json={'retention_days': retention_days})

    # Assert
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_changing_the_retention_is_recorded_as_an_instance_wide_event(audit):
    # Arrange
    _sign_in_as_super_admin(audit)

    # Act
    audit.client.put(RETENTION_URL, json={'retention_days': 30})

    # Assert
    (event,) = await _stored_events(audit)
    assert event.action == 'instance.audit_log_retention.updated'
    assert event.org_id is None
    assert event.actor_email == 'alice@acme.org'
    assert event.changes == [
        {'field': 'audit_log_retention_days', 'old': 365, 'new': 30}
    ]


@pytest.mark.asyncio
async def test_saving_the_retention_unchanged_records_nothing(audit):
    # Arrange
    _sign_in_as_super_admin(audit)

    # Act
    response = audit.client.put(RETENTION_URL, json={'retention_days': 365})

    # Assert
    assert response.status_code == 200
    assert await _stored_events(audit) == []


@pytest.mark.asyncio
async def test_the_maintenance_run_removes_only_events_older_than_the_retention(
    audit, maintenance_run
):
    # Arrange
    _sign_in_as_super_admin(audit)
    audit.client.put(RETENTION_URL, json={'retention_days': 30})
    await _record_event_aged(audit, days=40, target_name='EXPIRED_KEY')
    await _record_event_aged(audit, days=20, target_name='RECENT_KEY')

    # Act
    await maintenance_run()

    # Assert
    assert _target_names(audit) == ['RECENT_KEY']


@pytest.mark.asyncio
async def test_the_maintenance_run_removes_a_backlog_larger_than_one_batch(
    audit, maintenance_run, monkeypatch
):
    # Arrange
    monkeypatch.setattr('storage.audit_event_store.PURGE_BATCH_SIZE', 2)
    for days in (405, 404, 403, 402, 401):
        await _record_event_aged(audit, days=days, target_name=f'KEY_{days}')
    await _record_event_aged(audit, days=20, target_name='RECENT_KEY')

    # Act
    await maintenance_run()

    # Assert
    assert _target_names(audit) == ['RECENT_KEY']


@pytest.mark.asyncio
async def test_a_purge_that_is_stopped_keeps_the_batches_it_finished(
    audit, maintenance_run, monkeypatch
):
    # Arrange: the run is cut off at its second batch, as by the job deadline.
    monkeypatch.setattr('storage.audit_event_store.PURGE_BATCH_SIZE', 2)
    for days in (405, 404, 403, 402, 401):
        await _record_event_aged(audit, days=days, target_name=f'KEY_{days}')
    batches = []

    def stop_at_the_second_batch(conn, cursor, statement, *args):
        if statement.startswith('DELETE FROM audit_event'):
            batches.append(statement)
            if len(batches) == 2:
                raise RuntimeError('deadline exceeded')

    event.listen(
        audit.session_maker.kw['bind'].sync_engine,
        'before_cursor_execute',
        stop_at_the_second_batch,
    )

    # Act
    with pytest.raises(SystemExit):
        await maintenance_run()

    # Assert: the two oldest events stay deleted, newest first in the listing.
    assert _target_names(audit) == ['KEY_401', 'KEY_402', 'KEY_403']


# API keys, LLM keys and service accounts.

ACCOUNT_STORES = (
    'api_key_store',
    'audit_event_store',
    'device_code_store',
    'org_member_store',
    'org_store',
    'role_store',
    'saas_secrets_store',
    'service_account_git_connection_store',
    'user_store',
)
GITHUB_APP = {
    'provider': 'github',
    'app_id': 123,
    'installation_id': 456,
    'private_key': 'canary-private-key',
}
BITBUCKET_TOKEN = {
    'provider': 'bitbucket_data_center',
    'host': 'bitbucket.example.com',
    'token': 'canary-git-token',
}
MANAGED_LLM_KEY = 'sk-canary-managed-llm-key'
BYOR_LLM_KEY = 'sk-canary-byor-llm-key'


@pytest.fixture
async def accounts(
    monkeypatch, async_session_maker, session_maker, create_org, create_user
):
    """An org whose Admin, signed in with a browser, manages keys and service accounts.

    The routes run on the test database. Only what leaves the server is
    replaced: LiteLLM, the Git providers and the Automation Service.
    """
    for module in ACCOUNT_STORES:
        monkeypatch.setattr(f'storage.{module}.a_session_maker', async_session_maker)
    monkeypatch.setattr(
        'server.services.service_account_service.a_session_maker', async_session_maker
    )
    jwt = JwtService(
        keys=[EncryptionKey(kid='test', key=SecretStr('test-key'), active=True)]
    )
    monkeypatch.setattr('storage.encrypt_utils.get_jwt_service', lambda: jwt)
    with session_maker() as session:
        session.add_all(
            [Role(name='admin', rank=20), Role(name='service_account', rank=2000)]
        )
        session.commit()
        admin_role = session.scalars(select(Role.id).where(Role.name == 'admin')).one()
    org = create_org(name='Acme')
    admin = create_user(email='alice@acme.org', current_org_id=org.id)

    def join(org_id):
        with session_maker() as session:
            session.add(
                OrgMember(
                    org_id=org_id,
                    user_id=admin.id,
                    role_id=admin_role,
                    llm_api_key='sk-member',
                    status='active',
                )
            )
            session.commit()

    join(org.id)

    user_auth = MagicMock(spec=SaasUserAuth)
    user_auth.get_auth_type.return_value = AuthType.COOKIE
    user_auth.get_user_email = AsyncMock(return_value=admin.email)
    user_auth.is_service_account.return_value = False
    user_auth.get_effective_org_id = AsyncMock(return_value=org.id)
    for module in (
        'server.services.audit_service',
        'server.auth.org_context',
        'openhands.app_server.user_auth',
    ):
        monkeypatch.setattr(
            f'{module}.get_user_auth', AsyncMock(return_value=user_auth)
        )
    monkeypatch.setattr(
        audit_events.feature_flag_service, 'resolve', AsyncMock(return_value=True)
    )

    # LiteLLM: a new service account gets its key there, and LLM keys are
    # rotated there.
    litellm_settings = Settings(language='en')
    litellm_settings.update({'agent_settings_diff': {'llm': {'api_key': 'sk-member'}}})
    managed_keys = MagicMock()
    managed_keys.rotate_managed_llm_key = AsyncMock(
        return_value=ManagedLlmKeyRotation(
            status=ManagedLlmKeyStatus.ROTATED, new_key=MANAGED_LLM_KEY
        )
    )
    git_providers = 'server.routes.service_accounts.ServiceAccountGitConnectionService'
    for target, replacement in {
        'server.services.service_account_service.UserStore.create_default_settings': AsyncMock(
            return_value=litellm_settings
        ),
        'server.routes.service_accounts.is_litellm_enabled': AsyncMock(
            return_value=False
        ),
        'server.routes.service_accounts.AdminUserLifecycleService': lambda: (
            AdminUserLifecycleService(
                session_factory=async_session_maker, remote=AsyncMock()
            )
        ),
        'storage.lite_llm_manager.is_litellm_enabled': AsyncMock(return_value=True),
        'server.routes.api_keys.SaasSettingsStore.get_instance': AsyncMock(
            return_value=managed_keys
        ),
        'server.routes.api_keys.LiteLlmManager.verify_key': AsyncMock(
            return_value=True
        ),
        'server.routes.api_keys.LiteLlmManager.generate_key': AsyncMock(
            return_value=BYOR_LLM_KEY
        ),
        'server.routes.api_keys.OrgService.check_byor_export_enabled': AsyncMock(
            return_value=True
        ),
        f'{git_providers}._validate_github_private_key': MagicMock(),
        f'{git_providers}._validate_github_credentials': AsyncMock(),
        f'{git_providers}._validate_bitbucket_credentials': AsyncMock(),
        'server.routes.service_accounts.AUTOMATION_SERVICE_URL': '',
    }.items():
        monkeypatch.setattr(target, replacement)

    app = FastAPI()
    for router in (
        service_accounts_router,
        api_router,
        oauth_device_router,
        audit_events.audit_events_router,
    ):
        app.include_router(router)
    app.dependency_overrides[get_user_id] = lambda: str(admin.id)
    with TestClient(app, headers={'User-Agent': 'audit-test/1.0'}) as client:
        yield SimpleNamespace(
            client=client,
            org=org,
            admin=admin,
            join=join,
            managed_keys=managed_keys,
            session_maker=async_session_maker,
            base=f'/api/organizations/{org.id}',
        )


def _create_account(accounts):
    """Create the service account ``ci-bot`` and return the URL of its routes."""
    response = accounts.client.post(
        f'{accounts.base}/service-accounts', json={'name': 'ci-bot'}
    )
    assert response.status_code == 201, response.text
    return f'{accounts.base}/service-accounts/{response.json()["id"]}'


def _create_api_key(accounts, **body):
    response = accounts.client.post('/api/keys', json={'name': 'ci-deploy', **body})
    assert response.status_code == 200, response.text
    return response.json()


def _device_login(accounts):
    """Approve a device login in the browser, as the CLI's link asks."""
    user_code = accounts.client.post('/oauth/device/authorize').json()['user_code']
    return accounts.client.post(
        '/oauth/device/verify-authenticated', data={'user_code': user_code}
    )


@pytest.mark.asyncio
async def test_creating_a_service_account_records_who_did_it_and_from_where(accounts):
    # Act
    account = _create_account(accounts)

    # Assert
    (event,) = _events(accounts)
    del event['event_id'], event['occurred_at'], event['request_id']
    assert event == {
        'action': 'service_account.created',
        'category': 'service_account',
        'outcome': 'success',
        'actor_type': 'user',
        'actor_user_id': str(accounts.admin.id),
        'actor_email': 'alice@acme.org',
        'actor_role': 'admin',
        'auth_method': 'session',
        'target_type': 'service_account',
        'target_id': account.rsplit('/', 1)[1],
        'target_name': 'ci-bot',
        'changes': [],
        'metadata': {},
        'ip': 'testclient',
        'user_agent': 'audit-test/1.0',
        'source': 'app',
    }


@pytest.mark.asyncio
async def test_renaming_a_service_account_records_the_old_and_new_name(accounts):
    # Arrange
    account = _create_account(accounts)

    # Act
    accounts.client.patch(account, json={'name': 'deploy-bot'})

    # Assert
    event = _events(accounts)[0]
    assert event['action'] == 'service_account.renamed'
    assert event['target_name'] == 'deploy-bot'
    assert event['changes'] == [{'field': 'name', 'old': 'ci-bot', 'new': 'deploy-bot'}]


@pytest.mark.asyncio
async def test_renaming_a_service_account_to_its_own_name_records_nothing(accounts):
    # Arrange
    account = _create_account(accounts)

    # Act
    response = accounts.client.patch(account, json={'name': 'ci-bot'})

    # Assert
    assert response.status_code == 200
    assert _actions(accounts) == ['service_account.created']


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('operation', 'action'),
    [('disable', 'service_account.disabled'), ('enable', 'service_account.enabled')],
)
async def test_disabling_and_enabling_a_service_account_are_recorded(
    accounts, operation, action
):
    # Arrange
    account = _create_account(accounts)

    # Act
    response = accounts.client.post(f'{account}/{operation}')

    # Assert
    assert response.status_code == 200, response.text
    event = _events(accounts)[0]
    assert (event['action'], event['target_name']) == (action, 'ci-bot')
    assert event['ip'] == 'testclient'


@pytest.mark.asyncio
async def test_deleting_a_service_account_is_recorded_under_its_name(accounts):
    # Arrange
    account = _create_account(accounts)

    # Act
    response = accounts.client.delete(account)

    # Assert
    assert response.status_code == 204, response.text
    event = _events(accounts)[0]
    assert event['action'] == 'service_account.deleted'
    assert event['target_id'] == account.rsplit('/', 1)[1]
    assert event['target_name'] == 'ci-bot'


@pytest.mark.asyncio
async def test_setting_a_service_account_secret_records_its_name_only(accounts):
    # Arrange
    account = _create_account(accounts)

    # Act
    accounts.client.put(f'{account}/secrets/GITHUB_TOKEN', json={'value': SECRET_VALUE})

    # Assert
    event = _events(accounts)[0]
    assert event['action'] == 'service_account.secret.set'
    assert event['target_name'] == 'ci-bot'
    assert event['changes'] == [{'field': 'GITHUB_TOKEN'}]


@pytest.mark.asyncio
async def test_deleting_a_service_account_secret_is_recorded(accounts):
    # Arrange
    account = _create_account(accounts)
    accounts.client.put(f'{account}/secrets/GITHUB_TOKEN', json={'value': SECRET_VALUE})

    # Act
    accounts.client.delete(f'{account}/secrets/GITHUB_TOKEN')

    # Assert
    event = _events(accounts)[0]
    assert event['action'] == 'service_account.secret.deleted'
    assert event['target_name'] == 'ci-bot'
    assert event['changes'] == [{'field': 'GITHUB_TOKEN'}]


@pytest.mark.asyncio
async def test_replacing_a_git_connection_records_what_it_was_and_became(accounts):
    # Arrange
    account = _create_account(accounts)
    accounts.client.put(f'{account}/git-connection', json=GITHUB_APP)

    # Act
    response = accounts.client.put(f'{account}/git-connection', json=BITBUCKET_TOKEN)

    # Assert
    assert response.status_code == 200, response.text
    event = _events(accounts)[0]
    assert event['action'] == 'service_account.git_connection.set'
    assert event['target_name'] == 'ci-bot'
    assert event['changes'] == [
        {'field': 'provider', 'old': 'github', 'new': 'bitbucket_data_center'},
        {'field': 'host', 'old': None, 'new': 'bitbucket.example.com'},
        {'field': 'github_app_id', 'old': 123, 'new': None},
        {'field': 'github_installation_id', 'old': 456, 'new': None},
    ]


@pytest.mark.asyncio
async def test_removing_a_git_connection_records_what_it_was(accounts):
    # Arrange
    account = _create_account(accounts)
    accounts.client.put(f'{account}/git-connection', json=BITBUCKET_TOKEN)

    # Act
    accounts.client.delete(f'{account}/git-connection')

    # Assert
    event = _events(accounts)[0]
    assert event['action'] == 'service_account.git_connection.deleted'
    assert event['changes'] == [
        {'field': 'provider', 'old': 'bitbucket_data_center', 'new': None},
        {'field': 'host', 'old': 'bitbucket.example.com', 'new': None},
    ]


@pytest.mark.asyncio
async def test_removing_a_git_connection_that_is_not_there_records_nothing(accounts):
    # Arrange
    account = _create_account(accounts)

    # Act
    response = accounts.client.delete(f'{account}/git-connection')

    # Assert
    assert response.status_code == 204
    assert _actions(accounts) == ['service_account.created']


@pytest.mark.asyncio
async def test_creating_an_api_key_records_its_access_level_and_expiry(accounts):
    # Arrange
    expires_at = datetime.now(UTC) + timedelta(days=30)

    # Act
    key = _create_api_key(
        accounts, token_role='read_only', expires_at=expires_at.isoformat()
    )

    # Assert
    (event,) = _events(accounts)
    assert event['action'] == 'api_key.created'
    assert event['category'] == 'api_key'
    assert (event['actor_email'], event['ip']) == ('alice@acme.org', 'testclient')
    assert (event['target_type'], event['target_id'], event['target_name']) == (
        'api_key',
        str(key['id']),
        'ci-deploy',
    )
    token_role, expiry = event['changes']
    assert token_role == {'field': 'token_role', 'old': None, 'new': 'read_only'}
    assert expiry['field'] == 'expires_at'
    assert datetime.fromisoformat(expiry['new']) == expires_at


@pytest.mark.asyncio
async def test_an_api_key_for_all_organizations_is_recorded_where_the_user_acts(
    accounts,
):
    # Act
    key = _create_api_key(accounts, org_id=None)

    # Assert
    assert key['org_id'] is None
    (event,) = _events(accounts)
    assert event['action'] == 'api_key.created'
    assert event['changes'] == [
        {'field': 'token_role', 'old': None, 'new': 'full_access'}
    ]


@pytest.mark.asyncio
async def test_an_api_key_bound_to_another_organization_is_recorded_there(
    accounts, create_org
):
    # Arrange
    other_org = create_org()
    accounts.join(other_org.id)

    # Act
    key = _create_api_key(accounts, org_id=str(other_org.id))

    # Assert
    other = accounts.client.get(f'/api/organizations/{other_org.id}/audit-events')
    assert [
        (event['action'], event['target_id']) for event in other.json()['items']
    ] == [('api_key.created', str(key['id']))]
    assert _events(accounts) == []


@pytest.mark.asyncio
async def test_deleting_an_api_key_is_recorded(accounts):
    # Arrange
    key = _create_api_key(accounts)

    # Act
    response = accounts.client.delete(f'/api/keys/{key["id"]}')

    # Assert
    assert response.status_code == 200, response.text
    event = _events(accounts)[0]
    assert event['action'] == 'api_key.deleted'
    assert (event['target_id'], event['target_name']) == (str(key['id']), 'ci-deploy')
    assert event['ip'] == 'testclient'


@pytest.mark.asyncio
async def test_a_device_login_records_the_api_key_it_creates(accounts):
    # Act
    response = _device_login(accounts)

    # Assert
    assert response.status_code == 200, response.text
    (event,) = _events(accounts)
    assert event['action'] == 'api_key.created'
    assert event['actor_email'] == 'alice@acme.org'
    assert event['target_type'] == 'api_key'
    assert event['target_name'].startswith('Device Link Access Key (')
    assert [change['field'] for change in event['changes']] == [
        'token_role',
        'expires_at',
    ]


@pytest.mark.asyncio
async def test_a_device_login_succeeds_when_its_key_cannot_be_read_back(
    accounts, monkeypatch
):
    # Arrange
    monkeypatch.setattr(
        'storage.api_key_store.ApiKeyStore.list_api_keys',
        AsyncMock(side_effect=RuntimeError('database unavailable')),
    )

    # Act
    response = _device_login(accounts)

    # Assert
    assert response.status_code == 200, response.text


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['managed', 'byor'])
async def test_rotating_an_llm_key_is_recorded(accounts, kind):
    # Act
    response = accounts.client.post(f'/api/keys/llm/{kind}/refresh')

    # Assert
    assert response.status_code == 200, response.text
    (event,) = _events(accounts)
    assert (event['action'], event['category']) == ('llm_key.rotated', 'api_key')
    assert (event['actor_email'], event['ip']) == ('alice@acme.org', 'testclient')
    assert (event['target_type'], event['target_id'], event['target_name']) == (
        'llm_key',
        kind,
        kind,
    )


@pytest.mark.asyncio
async def test_a_refused_llm_key_rotation_records_nothing(accounts):
    # Arrange: the member brought their own LLM key, so there is none to rotate.
    accounts.managed_keys.rotate_managed_llm_key.return_value = ManagedLlmKeyRotation(
        status=ManagedLlmKeyStatus.BYOK
    )

    # Act
    response = accounts.client.post('/api/keys/llm/managed/refresh')

    # Assert
    assert response.status_code == 400
    assert _events(accounts) == []


@pytest.mark.asyncio
async def test_keys_and_service_account_credentials_are_never_recorded(
    accounts, audit_stream
):
    # Arrange
    audit_stream.set_level(logging.DEBUG)
    account = _create_account(accounts)

    # Act
    accounts.client.put(
        f'{account}/secrets/GITHUB_TOKEN',
        json={'value': SECRET_VALUE, 'description': DESCRIPTION},
    )
    accounts.client.put(f'{account}/git-connection', json=GITHUB_APP)
    accounts.client.put(f'{account}/git-connection', json=BITBUCKET_TOKEN)
    api_key = _create_api_key(accounts)['key']
    accounts.client.post('/api/keys/llm/managed/refresh')
    byor_key = accounts.client.post('/api/keys/llm/byor/refresh').json()['key']

    # Assert: the table, the API and the log stream each hold the events, and
    # none of them holds a key, a token or a secret value.
    assert byor_key == BYOR_LLM_KEY
    async with accounts.session_maker() as session:
        rows = await session.scalars(
            text('SELECT row_to_json(event)::text FROM audit_event event')
        )
        stored = ''.join(rows)
    listed = json.dumps(_events(accounts))
    logged = json.dumps([vars(line) for line in audit_stream.records], default=str)
    for recorded in (stored, listed, logged):
        for action in (
            'service_account.secret.set',
            'service_account.git_connection.set',
            'api_key.created',
            'llm_key.rotated',
        ):
            assert action in recorded
        for credential in (
            SECRET_VALUE,
            DESCRIPTION,
            GITHUB_APP['private_key'],
            BITBUCKET_TOKEN['token'],
            api_key,
            MANAGED_LLM_KEY,
            BYOR_LLM_KEY,
        ):
            assert credential not in recorded
