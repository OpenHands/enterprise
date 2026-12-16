"""The organization audit log through HTTP and real PostgreSQL storage.

Org secrets, members, invitations and the organization itself are changed
through their own routes and the result is read back from
``GET /api/organizations/{org_id}/audit-events``, so every test checks what an
Admin opening the audit log would see. The retention is set through
``/api/admin/audit-log-retention`` and enforced by the maintenance run.
"""

import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import event, select, text

import run_maintenance_tasks
from openhands.app_server.services.jwt_service import JwtService
from openhands.app_server.user_auth import get_user_id, get_user_settings_store
from openhands.app_server.user_auth.user_auth import AuthType
from openhands.app_server.utils.encryption_key import EncryptionKey
from server.auth.saas_user_auth import SaasUserAuth
from server.maintenance_task_processor import (
    audit_event_retention_processor,
    managed_llm_key_ownership_processor,
    worklog_orphan_purge_processor,
)
from server.routes import audit_events
from server.routes.org_invitations import accept_router, invitation_router
from server.routes.org_secrets import org_secrets_router
from server.routes.orgs import org_router
from server.services.audit_service import (
    record_default_org_change,
    record_invitation_accepted,
    record_member_joined,
)
from server.services.feature_flag_service import feature_flag_service
from storage.audit_event import AuditEvent
from storage.audit_event_store import AuditEventStore
from storage.org_invitation_store import OrgInvitationStore
from storage.org_member import OrgMember
from storage.org_secrets_store import OrgSecretsStore
from storage.role import Role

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
    del event['event_id'], event['occurred_at']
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


# Members, invitations and the organization itself.

TEAM_STORES = (
    'audit_event_store',
    'org_git_claim_store',
    'org_invitation_store',
    'org_member_store',
    'org_store',
    'role_store',
    'user_store',
)


@pytest.fixture
async def team(
    monkeypatch, async_session_maker, session_maker, create_org, create_user
):
    """An org with an Owner and a Member, the Owner signed in with a browser.

    The routes run on the test database. Only what leaves the server is
    replaced: LiteLLM, the invitation email, the rate limiter and the license.
    """
    for module in TEAM_STORES:
        monkeypatch.setattr(f'storage.{module}.a_session_maker', async_session_maker)
    with session_maker() as session:
        session.add_all(
            [
                Role(name='owner', rank=10),
                Role(name='admin', rank=20),
                Role(name='member', rank=1000),
            ]
        )
        session.commit()
        roles = {role.name: role.id for role in session.scalars(select(Role))}
    org = create_org(name='Acme', contact_name='Olivia', contact_email='it@acme.org')
    owner = create_user(email='olivia@acme.org')
    member = create_user(email='mark@acme.org')

    def join(user, role):
        with session_maker() as session:
            session.add(
                OrgMember(
                    org_id=org.id,
                    user_id=user.id,
                    role_id=roles[role],
                    llm_api_key='sk-member',
                    status='active',
                )
            )
            session.commit()

    join(owner, 'owner')
    join(member, 'member')

    # Who the next request comes from. A session carries the user's email.
    session = SimpleNamespace(user=owner)
    user_auth = MagicMock(spec=SaasUserAuth)
    user_auth.get_auth_type.return_value = AuthType.COOKIE
    user_auth.get_user_email = AsyncMock(side_effect=lambda: session.user.email)
    user_auth.is_service_account.return_value = False
    user_auth.get_target_org_id_for_permission_check = AsyncMock(return_value=None)
    for module in ('server.services.audit_service', 'server.auth.org_context'):
        monkeypatch.setattr(
            f'{module}.get_user_auth', AsyncMock(return_value=user_auth)
        )
    monkeypatch.setattr(
        audit_events.feature_flag_service, 'resolve', AsyncMock(return_value=True)
    )

    litellm_settings = SimpleNamespace(
        agent_settings=SimpleNamespace(
            llm=SimpleNamespace(api_key=SecretStr('sk-member'))
        )
    )
    for target, replacement in {
        'server.services.org_member_service.LiteLlmManager.remove_user_from_team': AsyncMock(),
        'storage.org_store.LiteLlmManager.update_team': AsyncMock(),
        'storage.org_service.LiteLlmManager.get_user_team_info': AsyncMock(
            return_value=None
        ),
        'storage.org_service.OrgService.create_litellm_integration': AsyncMock(
            return_value=litellm_settings
        ),
        'server.services.org_invitation_service.SMTPEmailService.send_invitation_email': MagicMock(),
        'server.services.org_invitation_service.check_can_add_user': AsyncMock(),
        'server.routes.org_invitations.check_rate_limit_by_user_id': AsyncMock(),
        'server.routes.orgs.invalidate_org_claim_cache': AsyncMock(),
    }.items():
        monkeypatch.setattr(target, replacement)

    app = FastAPI()
    for router in (
        org_router,
        invitation_router,
        accept_router,
        audit_events.audit_events_router,
    ):
        app.include_router(router)
    app.dependency_overrides[get_user_id] = lambda: str(session.user.id)
    app.dependency_overrides[get_user_settings_store] = lambda: None
    with TestClient(app, headers={'User-Agent': 'audit-test/1.0'}) as client:
        yield SimpleNamespace(
            client=client,
            org=org,
            owner=owner,
            member=member,
            session=session,
            join=join,
            roles=roles,
            create_user=create_user,
            create_org=create_org,
            session_maker=async_session_maker,
            base=f'/api/organizations/{org.id}',
        )


def _sign_in_request() -> Request:
    """A request that signs a user in: it has an address, but no session yet."""
    return Request(
        {
            'type': 'http',
            'method': 'GET',
            'path': '/oauth/keycloak/callback',
            'query_string': b'',
            'headers': [(b'user-agent', b'audit-test/1.0')],
            'client': ('203.0.113.9', 50000),
        }
    )


async def _stored_org_events(team, org_id):
    """An org's events as stored, for an org whose audit log no one can open."""
    async with team.session_maker() as session:
        rows = await session.scalars(
            select(AuditEvent)
            .where(AuditEvent.org_id == org_id)
            .order_by(AuditEvent.id)
        )
        return list(rows)


def _invite(team, *emails, role='member'):
    response = team.client.post(
        f'{team.base}/members/invite', json={'emails': list(emails), 'role': role}
    )
    assert response.status_code == 201, response.text
    return {item['email']: item['id'] for item in response.json()['successful']}


@pytest.mark.asyncio
async def test_changing_a_member_role_records_the_old_and_new_role(team):
    # Act
    response = team.client.patch(
        f'{team.base}/members/{team.member.id}', json={'role': 'admin'}
    )

    # Assert
    assert response.status_code == 200, response.text
    (event,) = _events(team)
    del event['event_id'], event['occurred_at']
    assert event == {
        'action': 'org.member.role_changed',
        'category': 'member',
        'outcome': 'success',
        'actor_type': 'user',
        'actor_user_id': str(team.owner.id),
        'actor_email': 'olivia@acme.org',
        'actor_role': 'owner',
        'auth_method': 'session',
        'target_type': 'org_member',
        'target_id': str(team.member.id),
        'target_name': 'mark@acme.org',
        'changes': [{'field': 'role', 'old': 'member', 'new': 'admin'}],
        'metadata': {},
        'ip': 'testclient',
        'user_agent': 'audit-test/1.0',
        'source': 'app',
    }


@pytest.mark.asyncio
async def test_setting_the_role_a_member_already_has_records_nothing(team):
    # Act
    response = team.client.patch(
        f'{team.base}/members/{team.member.id}', json={'role': 'member'}
    )

    # Assert
    assert response.status_code == 200
    assert _events(team) == []


@pytest.mark.asyncio
async def test_removing_a_member_records_who_was_removed(team):
    # Act
    response = team.client.delete(f'{team.base}/members/{team.member.id}')

    # Assert
    assert response.status_code == 200, response.text
    (event,) = _events(team)
    assert event['action'] == 'org.member.removed'
    assert event['actor_email'] == 'olivia@acme.org'
    assert (event['target_id'], event['target_name']) == (
        str(team.member.id),
        'mark@acme.org',
    )
    assert event['changes'] == [{'field': 'role', 'old': 'member', 'new': None}]


@pytest.mark.asyncio
async def test_a_refused_member_change_records_nothing(team):
    # Arrange
    team.session.user = team.member

    # Act
    response = team.client.delete(f'{team.base}/members/{team.owner.id}')

    # Assert
    assert response.status_code == 403
    team.session.user = team.owner
    assert _events(team) == []


@pytest.mark.asyncio
async def test_inviting_people_records_one_event_for_each_invitation(team):
    # Act
    invited = _invite(team, 'ann@acme.org', 'ben@acme.org', role='admin')

    # Assert
    events = _events(team)
    assert [event['action'] for event in events] == ['org.member.invited'] * 2
    assert {(event['target_id'], event['target_name']) for event in events} == {
        (str(invitation_id), email) for email, invitation_id in invited.items()
    }
    for invited_event in events:
        assert invited_event['target_type'] == 'org_invitation'
        assert invited_event['changes'] == [
            {'field': 'role', 'old': None, 'new': 'admin'}
        ]


@pytest.mark.asyncio
async def test_revoking_an_invitation_is_recorded(team):
    # Arrange
    invited = _invite(team, 'ann@acme.org')

    # Act
    response = team.client.delete(
        f'{team.base}/members/invite/{invited["ann@acme.org"]}'
    )

    # Assert
    assert response.status_code == 204
    event = _events(team)[0]
    assert event['action'] == 'org.invitation.revoked'
    assert (event['target_id'], event['target_name']) == (
        str(invited['ann@acme.org']),
        'ann@acme.org',
    )


@pytest.mark.asyncio
async def test_accepting_an_invitation_records_the_person_who_joined(team):
    # Arrange
    invited = _invite(team, 'ann@acme.org', role='admin')
    invitation = await OrgInvitationStore.get_invitation_by_id(invited['ann@acme.org'])
    ann = team.create_user(email='ann@acme.org')
    team.session.user = ann

    # Act
    response = team.client.post(
        '/api/organizations/members/invite/accept', json={'token': invitation.token}
    )

    # Assert
    assert response.status_code == 200, response.text
    event = _events(team)[0]
    assert event['action'] == 'org.invitation.accepted'
    assert (event['actor_user_id'], event['actor_email'], event['actor_role']) == (
        str(ann.id),
        'ann@acme.org',
        'admin',
    )
    assert event['auth_method'] == 'session'
    assert (event['target_type'], event['target_name']) == (
        'org_invitation',
        'ann@acme.org',
    )
    assert event['changes'] == [{'field': 'role', 'old': None, 'new': 'admin'}]


@pytest.mark.asyncio
async def test_an_invitation_accepted_while_signing_in_names_who_signed_in(team):
    # Arrange: the invited person signs in, and the invitation is accepted for
    # them. The request has no session to read the actor from.
    invited = _invite(team, 'ann@acme.org')
    invitation = await OrgInvitationStore.get_invitation_by_id(invited['ann@acme.org'])
    ann = team.create_user(email='ann@acme.org')
    team.join(ann, 'member')
    team.session.user = None

    # Act
    await record_invitation_accepted(
        _sign_in_request(), str(ann.id), invitation, signing_in=ann
    )

    # Assert
    team.session.user = team.owner
    event = _events(team)[0]
    assert event['action'] == 'org.invitation.accepted'
    assert (event['actor_user_id'], event['actor_email'], event['actor_role']) == (
        str(ann.id),
        'ann@acme.org',
        'member',
    )
    assert event['auth_method'] is None
    assert event['ip'] == '203.0.113.9'


@pytest.mark.asyncio
async def test_a_person_who_joins_by_signing_in_is_recorded_as_the_actor(team):
    # Arrange: a join through a sign-up link, the default org or a mapped group.
    ann = team.create_user(email='ann@acme.org')
    team.join(ann, 'member')
    team.session.user = None

    # Act
    await record_member_joined(_sign_in_request(), ann, team.org.id, 'member')

    # Assert
    team.session.user = team.owner
    (event,) = _events(team)
    del event['event_id'], event['occurred_at']
    assert event == {
        'action': 'org.member.joined',
        'category': 'member',
        'outcome': 'success',
        'actor_type': 'user',
        'actor_user_id': str(ann.id),
        'actor_email': 'ann@acme.org',
        'actor_role': 'member',
        'auth_method': None,
        'target_type': 'org_member',
        'target_id': str(ann.id),
        'target_name': 'ann@acme.org',
        'changes': [{'field': 'role', 'old': None, 'new': 'member'}],
        'metadata': {},
        'ip': '203.0.113.9',
        'user_agent': 'audit-test/1.0',
        'source': 'app',
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('created', 'action', 'changes'),
    [
        (
            True,
            'org.created',
            [{'field': 'owner', 'old': None, 'new': 'olivia@acme.org'}],
        ),
        (False, 'org.member.joined', [{'field': 'role', 'old': None, 'new': 'member'}]),
    ],
)
async def test_signing_in_to_the_default_org_records_creating_or_joining_it(
    team, created, action, changes
):
    # Act
    await record_default_org_change(
        _sign_in_request(), team.owner, team.org, created=created
    )

    # Assert
    (event,) = _events(team)
    assert (event['action'], event['changes']) == (action, changes)
    assert event['actor_email'] == 'olivia@acme.org'


@pytest.mark.asyncio
async def test_renaming_an_org_records_the_old_and_new_name(team):
    # Act
    response = team.client.patch(
        team.base,
        json={'name': 'Acme Corp', 'enable_shared_conversation_discovery': False},
    )

    # Assert: a setting that is not part of the org's name or contact details
    # is recorded by name only.
    assert response.status_code == 200, response.text
    (event,) = _events(team)
    assert event['action'] == 'org.updated'
    assert event['category'] == 'organization'
    assert (event['target_type'], event['target_id'], event['target_name']) == (
        'org',
        str(team.org.id),
        'Acme Corp',
    )
    assert event['changes'] == [
        {'field': 'enable_shared_conversation_discovery'},
        {'field': 'name', 'old': 'Acme', 'new': 'Acme Corp'},
    ]


@pytest.mark.asyncio
async def test_saving_the_name_an_org_already_has_records_nothing(team):
    # Act
    response = team.client.patch(team.base, json={'name': 'Acme'})

    # Assert
    assert response.status_code == 200
    assert _events(team) == []


@pytest.mark.asyncio
async def test_a_deleted_org_keeps_its_name_and_its_owner_in_the_event(
    team, monkeypatch
):
    # Arrange: deleting an org deletes its memberships, so afterwards neither
    # the org's name nor the Owner's role can be read.
    async def delete_org(user_id, org_id):
        async with team.session_maker() as session:
            await session.execute(
                text('DELETE FROM org_member WHERE org_id = :id'), {'id': org_id}
            )
            await session.execute(
                text('DELETE FROM org WHERE id = :id'), {'id': org_id}
            )
            await session.commit()
        return team.org

    monkeypatch.setattr(
        'server.routes.orgs.OrgService.delete_org_with_cleanup', delete_org
    )

    # Act
    response = team.client.delete(team.base)

    # Assert
    assert response.status_code == 200, response.text
    (event,) = await _stored_org_events(team, team.org.id)
    assert event.action == 'org.deleted'
    assert (event.org_name, event.target_name) == ('Acme', 'Acme')
    assert (event.actor_email, event.actor_role) == ('olivia@acme.org', 'owner')


@pytest.mark.asyncio
async def test_creating_an_org_records_its_owner(team, monkeypatch):
    # Arrange: only a Super Admin can create an org.
    team.session.user = team.create_user(email='root@acme.org')
    monkeypatch.setattr(
        'server.auth.authorization.get_user_super_role',
        AsyncMock(return_value=SimpleNamespace(name='admin')),
    )
    created = team.create_org(
        name='Beta', contact_name='Mark', contact_email='mark@acme.org'
    )
    monkeypatch.setattr(
        'server.routes.orgs.OrgService.create_org_with_owner',
        AsyncMock(return_value=created),
    )

    # Act
    response = team.client.post(
        '/api/organizations',
        json={
            'name': 'Beta',
            'contact_name': 'Mark',
            'contact_email': 'mark@acme.org',
            'owner_user_id': str(team.member.id),
        },
    )

    # Assert
    assert response.status_code == 201, response.text
    (event,) = await _stored_org_events(team, created.id)
    assert event.action == 'org.created'
    assert (event.actor_email, event.target_name) == ('root@acme.org', 'Beta')
    assert event.changes == [{'field': 'owner', 'old': None, 'new': 'mark@acme.org'}]


@pytest.mark.asyncio
async def test_claiming_a_git_organization_is_recorded(team):
    # Act
    response = team.client.post(
        f'{team.base}/git-claims',
        json={'provider': 'github', 'git_organization': 'Acme-Inc'},
    )

    # Assert
    assert response.status_code == 201, response.text
    (event,) = _events(team)
    assert event['action'] == 'org.git_claim.added'
    assert (event['target_type'], event['target_id'], event['target_name']) == (
        'org_git_claim',
        response.json()['id'],
        'github/acme-inc',
    )


@pytest.mark.asyncio
async def test_removing_a_git_organization_claim_is_recorded(team):
    # Arrange
    claim = team.client.post(
        f'{team.base}/git-claims',
        json={'provider': 'github', 'git_organization': 'Acme-Inc'},
    ).json()

    # Act
    response = team.client.delete(f'{team.base}/git-claims/{claim["id"]}')

    # Assert
    assert response.status_code == 200, response.text
    event = _events(team)[0]
    assert event['action'] == 'org.git_claim.removed'
    assert (event['target_id'], event['target_name']) == (
        claim['id'],
        'github/acme-inc',
    )
