"""The organization audit log through HTTP and real PostgreSQL storage.

Org secrets, API keys, LLM keys, service accounts, members, invitations, the
organization itself, its settings and its budgets, Jira workspaces and Git
provider webhooks are changed through their own routes and the result is read
back from
``GET /api/organizations/{org_id}/audit-events``, so every test checks what an
Admin opening the audit log would see. The instance-wide log is read from
``GET /api/admin/audit-events``, as a Super Admin reads it. Either log is
downloaded as a file from its ``/export`` route. The retention is set through
``/api/admin/audit-log-retention`` and enforced by the maintenance run.
"""

import csv
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
import yaml
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import event, select, text
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

import run_maintenance_tasks
from integrations.gitlab.gitlab_service import SaaSGitLabService
from openhands.app_server.services.jwt_service import JwtService
from openhands.app_server.settings.settings_models import Settings
from openhands.app_server.user_auth import (
    get_user_id,
    get_user_settings_store,
    reject_service_account,
)
from openhands.app_server.user_auth.user_auth import AuthType
from openhands.app_server.utils.encryption_key import EncryptionKey
from server.auth.auth_error import NoCredentialsError
from server.auth.saas_user_auth import SaasUserAuth
from server.email_validation import get_admin_user_id
from server.logger import setup_json_logger
from server.maintenance_task_processor import (
    audit_event_retention_processor,
    managed_llm_key_ownership_processor,
    worklog_orphan_purge_processor,
)
from server.middleware import RequestIdMiddleware
from server.routes import audit_events, orgs
from server.routes.admin_users import admin_user_router
from server.routes.api_keys import api_router
from server.routes.feature_flags import feature_flag_router
from server.routes.gitlab_relay_admin import gitlab_relay_admin_router
from server.routes.instance_admin import instance_admin_router
from server.routes.integration import (
    azure_devops,
    bitbucket_dc,
    gitlab,
    jira,
    jira_dc,
)
from server.routes.oauth_device import oauth_device_router
from server.routes.oauth_providers_admin import oauth_provider_admin_router
from server.routes.org_invitations import accept_router, invitation_router
from server.routes.org_secrets import org_secrets_router
from server.routes.orgs import org_router
from server.routes.quota import quota_admin_router
from server.routes.service import service_router
from server.routes.service_accounts import service_accounts_router
from server.routes.super_admins import admin_users_router, super_admin_router
from server.routes.warm_runtimes import warm_runtime_admin_router
from server.services import keycloak_sign_in_events
from server.services.admin_user_lifecycle_service import AdminUserLifecycleService
from server.services.audit_service import (
    record_auth_event,
    record_default_org_change,
    record_invitation_accepted,
    record_member_joined,
    record_sign_in_refused,
    record_sign_out,
)
from server.services.feature_flag_service import feature_flag_service
from server.services.org_app_settings_service import OrgAppSettingsService
from server.services.org_budget_service import (
    BudgetChangeRejectedError,
    BudgetFinancialSnapshotResult,
    OrgBudgetService,
)
from server.services.warm_runtime_admin_service import WarmRuntimeAdminService
from server.verified_models.verified_model_router import (
    api_router as model_catalog_router,
)
from server.verified_models.verified_model_service import (
    VerifiedModelService,
    verified_model_store_dependency,
)
from storage.all_hands import ConversationAuditEvent
from storage.audit_event import AuditEvent
from storage.audit_event_store import AuditEventStore
from storage.auth_provider_user_store import AuthProviderUserStore
from storage.feature_flag_store import FeatureFlagStore
from storage.org_app_settings_store import OrgAppSettingsStore
from storage.org_invitation_store import OrgInvitationStore
from storage.org_member import OrgMember
from storage.org_secrets_store import OrgSecretsStore
from storage.org_store import OrgStore
from storage.quota_increase_request import QuotaIncreaseRequest
from storage.role import Role
from storage.saas_settings_store import ManagedLlmKeyRotation, ManagedLlmKeyStatus
from tests.unit.fake_runtime_api import API_KEY, create_fake_runtime_api

COMPOSE_FILE = Path(__file__).resolve().parents[4] / 'docker-compose.yml'
USER_ID = str(uuid4())
RETENTION_URL = '/api/admin/audit-log-retention'
INSTANCE_URL = '/api/admin/audit-events'
ORG_EXPORT_URL = '/api/organizations/{org_id}/audit-events/export'
INSTANCE_EXPORT_URL = f'{INSTANCE_URL}/export'
SECRET_VALUE = 'canary-secret-value'
DESCRIPTION = 'canary-description'
HOSTS = ['api.example.com', 'files.example.com']


@pytest.fixture
async def audit(monkeypatch, async_session_maker, create_org):
    """An org whose Admin signs in with a browser session, the audit log on."""
    for module in (
        'org_secrets_store',
        'audit_event_store',
        'all_hands',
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
    app.include_router(audit_events.admin_audit_events_router)
    app.include_router(audit_events.audit_log_retention_router)
    # As in saas_server: every request gets an ID.
    app.add_middleware(RequestIdMiddleware)
    app.dependency_overrides[get_user_id] = lambda: USER_ID
    with TestClient(app, headers={'User-Agent': 'audit-test/1.0'}) as client:
        yield SimpleNamespace(
            app=app,
            client=client,
            role=role,
            role_lookup=role_lookup,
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


def _create_secret_through_compose(audit, peer, forwarded_for):
    """Create a secret from ``peer``, the app trusting what a stock Compose install trusts."""
    setting = yaml.safe_load(COMPOSE_FILE.read_text())['services']['app'][
        'environment'
    ]['FORWARDED_ALLOW_IPS']
    trusted = re.sub(r'\$\{\w+:?-([^}]*)\}', r'\1', setting)
    client = TestClient(
        ProxyHeadersMiddleware(audit.app, trusted_hosts=trusted), client=(peer, 50000)
    )
    response = client.post(
        f'{audit.base}/secrets',
        json={'name': 'STRIPE_KEY', 'value': SECRET_VALUE},
        headers={'X-Forwarded-For': forwarded_for},
    )
    assert response.status_code == 201, response.text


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


def _events(audit, **filters):
    """The org's audit events that match ``filters``, newest first."""
    response = audit.client.get(f'{audit.base}/audit-events', params=filters)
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


def _target_names(audit, **filters):
    return [event['target_name'] for event in _events(audit, **filters)]


def _record_secret_history(audit):
    """Alice creates two secrets and deletes one, Bob creates a third, a Member
    is refused deleting one, and deleting one that is not there fails.
    """
    _create_secret(audit, 'STRIPE_KEY')
    _create_secret(audit, 'OPENAI_KEY')
    audit.client.delete(f'{audit.base}/secrets/OPENAI_KEY')
    audit.user_auth.get_user_email.return_value = 'bob@acme.org'
    _create_secret(audit, 'stripe_backup')
    audit.user_auth.get_user_email.return_value = 'alice@acme.org'
    _request_as_member(audit, 'DELETE', '/secrets/STRIPE_KEY')
    audit.client.delete(f'{audit.base}/secrets/MISSING')


def _rename_secret(audit, name, new_name):
    response = audit.client.put(f'{audit.base}/secrets/{name}', json={'name': new_name})
    assert response.status_code == 200, response.text


def _secret_summaries(audit):
    """What the log says about each secret of the org, by the secret's name:
    who created it, who changed it last and what that change was.
    """
    response = audit.client.get(f'{audit.base}/audit-events/secrets')
    assert response.status_code == 200, response.text
    return {
        item['name']: (
            item['created'] and item['created']['actor_email'],
            item['last_changed']['actor_email'],
            item['last_changed']['action'],
        )
        for item in response.json()['items']
    }


async def _purge_events_so_far():
    """Remove every event recorded until now, as the retention does to old ones."""
    await AuditEventStore.purge_before(datetime.now(UTC) + timedelta(minutes=1))


def _sign_in_as_super_admin(audit):
    superadmin = MagicMock()
    superadmin.name = 'admin'
    audit.super_role.return_value = superadmin


def _instance_events(audit, **filters):
    """The audit events of the whole instance, newest first."""
    response = audit.client.get(INSTANCE_URL, params=filters)
    assert response.status_code == 200, response.text
    return response.json()['items']


def _export(audit, url=ORG_EXPORT_URL, **params):
    """The download of the org's audit log, or of the log at ``url``."""
    response = audit.client.get(url.format(org_id=audit.org_id), params=params)
    assert response.status_code == 200, response.text
    return response


def _exported_events(audit, url=ORG_EXPORT_URL, **filters):
    """The events of an NDJSON export, in the order of the file."""
    exported = _export(audit, url, format='ndjson', **filters)
    return [json.loads(line) for line in exported.text.splitlines()]


def _exported_rows(audit, **filters):
    """The rows under the header of a CSV export, in the order of the file."""
    exported = _export(audit, format='csv', **filters)
    return list(csv.DictReader(StringIO(exported.text)))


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
    ('filters', 'targets'),
    [
        ({'action': 'org.secret.deleted'}, ['MISSING', 'STRIPE_KEY', 'OPENAI_KEY']),
        ({'category': 'member'}, []),
        ({'outcome': 'denied'}, ['STRIPE_KEY']),
        ({'actor_email': 'BOB@acme.org'}, ['stripe_backup']),
        (
            {'target_type': 'org_secret', 'target_id': 'OPENAI_KEY'},
            ['OPENAI_KEY', 'OPENAI_KEY'],
        ),
        # Part of a target name or of an actor's address, in any case.
        ({'search': 'STRIPE'}, ['STRIPE_KEY', 'stripe_backup', 'STRIPE_KEY']),
        ({'search': 'bob'}, ['stripe_backup']),
        # A wildcard is text: as a pattern this would match STRIPE_KEY.
        ({'search': 'S_RIPE'}, []),
        # An event has to match every filter.
        ({'action': 'org.secret.deleted', 'outcome': 'success'}, ['OPENAI_KEY']),
    ],
)
async def test_the_audit_log_can_be_narrowed(audit, filters, targets):
    # Arrange
    _record_secret_history(audit)

    # Act
    listed = _target_names(audit, **filters)

    # Assert
    assert listed == targets


@pytest.mark.asyncio
async def test_the_audit_log_can_be_narrowed_to_a_time_range(audit):
    # Arrange
    for name in ('FIRST_KEY', 'SECOND_KEY', 'THIRD_KEY'):
        _create_secret(audit, name)
    third, second, first = (event['occurred_at'] for event in _events(audit))

    # Act: from the second event on, and up to but not including the third.
    since_second = _target_names(audit, occurred_at__gte=second)
    before_third = _target_names(audit, occurred_at__lt=third)
    only_second = _target_names(audit, occurred_at__gte=second, occurred_at__lt=third)

    # Assert
    assert since_second == ['THIRD_KEY', 'SECOND_KEY']
    assert before_third == ['SECOND_KEY', 'FIRST_KEY']
    assert only_second == ['SECOND_KEY']


@pytest.mark.asyncio
async def test_a_time_with_no_utc_offset_is_rejected(audit):
    # Act
    response = audit.client.get(
        f'{audit.base}/audit-events',
        params={'occurred_at__gte': '2026-12-01T00:00:00'},
    )

    # Assert
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_the_next_page_stays_inside_the_filters(audit):
    # Arrange
    _record_secret_history(audit)
    created = {'action': 'org.secret.created', 'limit': 2}

    # Act
    first = audit.client.get(f'{audit.base}/audit-events', params=created).json()
    second = audit.client.get(
        f'{audit.base}/audit-events',
        params=created | {'page_id': first['next_page_id']},
    ).json()

    # Assert
    assert [event['target_name'] for event in first['items']] == [
        'stripe_backup',
        'OPENAI_KEY',
    ]
    assert [event['target_name'] for event in second['items']] == ['STRIPE_KEY']
    assert second['next_page_id'] is None


@pytest.mark.asyncio
async def test_a_secret_history_follows_the_secret_through_a_rename(audit):
    # Arrange
    _create_secret(audit, 'STRIPE_KEY')
    _create_secret(audit, 'OPENAI_KEY')
    _rename_secret(audit, 'STRIPE_KEY', 'STRIPE_LIVE_KEY')
    _replace_value(audit, 'STRIPE_LIVE_KEY', 'next-value')

    # Act
    history = _events(audit, secret_history='STRIPE_LIVE_KEY')

    # Assert
    assert [(event['action'], event['target_name']) for event in history] == [
        ('org.secret.value_replaced', 'STRIPE_LIVE_KEY'),
        ('org.secret.updated', 'STRIPE_LIVE_KEY'),
        ('org.secret.created', 'STRIPE_KEY'),
    ]


@pytest.mark.asyncio
async def test_a_secret_history_keeps_apart_two_secrets_that_had_the_same_name(audit):
    # Arrange: STRIPE_KEY is renamed, then a new secret takes the name.
    _create_secret(audit, 'STRIPE_KEY')
    _rename_secret(audit, 'STRIPE_KEY', 'STRIPE_LIVE_KEY')
    audit.user_auth.get_user_email.return_value = 'bob@acme.org'
    _create_secret(audit, 'STRIPE_KEY')

    # Act
    renamed = _events(audit, secret_history='STRIPE_LIVE_KEY')
    newer = _events(audit, secret_history='STRIPE_KEY')

    # Assert
    assert [(event['action'], event['actor_email']) for event in renamed] == [
        ('org.secret.updated', 'alice@acme.org'),
        ('org.secret.created', 'alice@acme.org'),
    ]
    assert [(event['action'], event['actor_email']) for event in newer] == [
        ('org.secret.created', 'bob@acme.org')
    ]


@pytest.mark.asyncio
async def test_a_secret_history_starts_at_the_oldest_event_the_log_still_has(audit):
    # Arrange: the retention has removed the creation.
    _create_secret(audit, 'STRIPE_KEY')
    await _purge_events_so_far()
    _replace_value(audit, 'STRIPE_KEY', 'next-value')
    _rename_secret(audit, 'STRIPE_KEY', 'STRIPE_LIVE_KEY')

    # Act
    history = _events(audit, secret_history='STRIPE_LIVE_KEY')

    # Assert
    assert [(event['action'], event['target_name']) for event in history] == [
        ('org.secret.updated', 'STRIPE_LIVE_KEY'),
        ('org.secret.value_replaced', 'STRIPE_KEY'),
    ]


@pytest.mark.asyncio
async def test_a_secret_history_can_be_narrowed_like_the_rest_of_the_log(audit):
    # Arrange
    _create_secret(audit, 'STRIPE_KEY')
    _rename_secret(audit, 'STRIPE_KEY', 'STRIPE_LIVE_KEY')
    _create_secret(audit, 'OPENAI_KEY')

    # Act
    created = _target_names(
        audit, secret_history='STRIPE_LIVE_KEY', action='org.secret.created'
    )

    # Assert
    assert created == ['STRIPE_KEY']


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
async def test_the_secret_summary_names_who_created_a_secret_and_who_changed_it_last(
    audit,
):
    # Arrange
    _create_secret(audit, 'STRIPE_KEY')
    _create_secret(audit, 'OPENAI_KEY')
    audit.user_auth.get_user_email.return_value = 'bob@acme.org'
    _replace_value(audit, 'STRIPE_KEY', 'next-value')

    # Act
    summaries = _secret_summaries(audit)

    # Assert
    assert summaries == {
        'STRIPE_KEY': ('alice@acme.org', 'bob@acme.org', 'org.secret.value_replaced'),
        'OPENAI_KEY': ('alice@acme.org', 'alice@acme.org', 'org.secret.created'),
    }


@pytest.mark.asyncio
async def test_the_secret_summary_lists_a_renamed_secret_under_its_new_name(audit):
    # Arrange
    _create_secret(audit, 'STRIPE_KEY')
    audit.user_auth.get_user_email.return_value = 'bob@acme.org'
    _rename_secret(audit, 'STRIPE_KEY', 'STRIPE_LIVE_KEY')

    # Act
    summaries = _secret_summaries(audit)

    # Assert
    assert summaries == {
        'STRIPE_LIVE_KEY': ('alice@acme.org', 'bob@acme.org', 'org.secret.updated')
    }


@pytest.mark.asyncio
async def test_the_secret_summary_leaves_out_a_deleted_secret(audit):
    # Arrange
    _create_secret(audit, 'STRIPE_KEY')
    _create_secret(audit, 'OPENAI_KEY')
    audit.client.delete(f'{audit.base}/secrets/OPENAI_KEY')

    # Act
    summaries = _secret_summaries(audit)

    # Assert
    assert list(summaries) == ['STRIPE_KEY']


@pytest.mark.asyncio
async def test_the_secret_summary_names_the_creator_of_the_secret_that_exists_now(
    audit,
):
    # Arrange: a deleted secret had the same name.
    _create_secret(audit, 'STRIPE_KEY')
    audit.client.delete(f'{audit.base}/secrets/STRIPE_KEY')
    audit.user_auth.get_user_email.return_value = 'bob@acme.org'
    _create_secret(audit, 'STRIPE_KEY')

    # Act
    summaries = _secret_summaries(audit)

    # Assert
    assert summaries == {
        'STRIPE_KEY': ('bob@acme.org', 'bob@acme.org', 'org.secret.created')
    }


@pytest.mark.asyncio
async def test_the_secret_summary_has_no_creator_once_the_creation_left_the_log(audit):
    # Arrange: the retention has removed both creations. OPENAI_KEY is not
    # changed afterwards, so the log has nothing on it.
    _create_secret(audit, 'STRIPE_KEY')
    _create_secret(audit, 'OPENAI_KEY')
    await _purge_events_so_far()
    audit.user_auth.get_user_email.return_value = 'bob@acme.org'
    _replace_value(audit, 'STRIPE_KEY', 'next-value')

    # Act
    summaries = _secret_summaries(audit)

    # Assert
    assert summaries == {
        'STRIPE_KEY': (None, 'bob@acme.org', 'org.secret.value_replaced')
    }


@pytest.mark.asyncio
async def test_a_refused_change_is_not_the_last_change_of_a_secret(audit):
    # Arrange
    _create_secret(audit, 'STRIPE_KEY')
    _request_as_member(audit, 'DELETE', '/secrets/STRIPE_KEY')

    # Act
    summaries = _secret_summaries(audit)

    # Assert
    assert summaries == {
        'STRIPE_KEY': ('alice@acme.org', 'alice@acme.org', 'org.secret.created')
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('role', 'status_code'), [('owner', 200), ('admin', 200), ('member', 403)]
)
async def test_only_owners_and_admins_can_read_the_secret_summary(
    audit, role, status_code
):
    # Arrange
    audit.role.name = role

    # Act
    response = audit.client.get(f'{audit.base}/audit-events/secrets')

    # Assert
    assert response.status_code == status_code


@pytest.mark.asyncio
async def test_the_secrets_of_another_organization_are_not_summarized(
    audit, create_org
):
    # Arrange
    _create_secret(audit)
    other_org = create_org()

    # Act
    response = audit.client.get(
        f'/api/organizations/{other_org.id}/audit-events/secrets'
    )

    # Assert
    assert response.json() == {'items': []}


@pytest.mark.asyncio
async def test_the_secret_summary_cannot_be_read_while_the_audit_log_is_turned_off(
    audit,
):
    # Arrange
    audit.flag.return_value = False

    # Act
    response = audit.client.get(f'{audit.base}/audit-events/secrets')

    # Assert
    assert response.status_code == 403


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
    assert (event.actor_email, event.actor_role) == ('alice@acme.org', 'superadmin')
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
async def test_a_super_admin_reads_the_events_of_every_org_and_of_the_instance(
    audit, create_org
):
    # Arrange: a change in each of two orgs, then an instance-wide one.
    other_org = create_org(name='Beta')
    _create_secret(audit)
    audit.client.post(
        f'/api/organizations/{other_org.id}/secrets',
        json={'name': 'BETA_KEY', 'value': SECRET_VALUE},
    )
    _sign_in_as_super_admin(audit)
    audit.client.put(RETENTION_URL, json={'retention_days': 30})

    # Act
    events = _instance_events(audit)

    # Assert
    assert [(event['action'], event['org_id']) for event in events] == [
        ('instance.audit_log_retention.updated', None),
        ('org.secret.created', str(other_org.id)),
        ('org.secret.created', str(audit.org_id)),
    ]
    assert [event['org_name'] for event in events][:2] == [None, 'Beta']


@pytest.mark.asyncio
@pytest.mark.parametrize('role', ['owner', 'admin'])
async def test_an_org_owner_or_admin_cannot_read_the_instance_audit_log(audit, role):
    # Arrange: the signed-in user has an org role and no instance role.
    audit.role.name = role

    # Act
    response = audit.client.get(INSTANCE_URL)

    # Assert
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_the_instance_audit_log_cannot_be_read_while_it_is_turned_off(audit):
    # Arrange
    _sign_in_as_super_admin(audit)
    audit.flag.return_value = False

    # Act
    response = audit.client.get(INSTANCE_URL)

    # Assert
    assert response.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('filters', 'actions'),
    [
        ({'instance_only': True}, ['instance.audit_log_retention.updated']),
        ({'action': 'org.secret.created'}, ['org.secret.created']),
        ({'actor_role': 'admin'}, ['org.secret.deleted', 'org.secret.created']),
        ({'actor_role': 'superadmin'}, ['instance.audit_log_retention.updated']),
        # A filter of an organization's list, alone and with one of its own:
        # only the Super Admin's event matches the search.
        ({'category': 'instance'}, ['instance.audit_log_retention.updated']),
        ({'actor_role': 'admin', 'search': 'retention'}, []),
    ],
)
async def test_the_instance_audit_log_can_be_narrowed(audit, filters, actions):
    # Arrange: an Admin creates and deletes a secret, a Super Admin changes the
    # retention.
    _create_secret(audit)
    audit.client.delete(f'{audit.base}/secrets/STRIPE_KEY')
    _sign_in_as_super_admin(audit)
    audit.client.put(RETENTION_URL, json={'retention_days': 30})

    # Act
    events = _instance_events(audit, **filters)

    # Assert
    assert [event['action'] for event in events] == actions


@pytest.mark.asyncio
async def test_the_instance_audit_log_can_be_narrowed_to_one_org(audit, create_org):
    # Arrange
    other_org = create_org()
    _create_secret(audit)
    audit.client.post(
        f'/api/organizations/{other_org.id}/secrets',
        json={'name': 'BETA_KEY', 'value': SECRET_VALUE},
    )
    _sign_in_as_super_admin(audit)

    # Act
    events = _instance_events(audit, org_id=str(other_org.id))

    # Assert
    assert [event['target_name'] for event in events] == ['BETA_KEY']


@pytest.mark.asyncio
async def test_the_instance_audit_log_is_read_one_page_at_a_time(audit):
    # Arrange
    for name in ('FIRST_KEY', 'SECOND_KEY', 'THIRD_KEY'):
        _create_secret(audit, name)
    _sign_in_as_super_admin(audit)

    # Act
    first = audit.client.get(INSTANCE_URL, params={'limit': 2}).json()
    second = audit.client.get(
        INSTANCE_URL, params={'limit': 2, 'page_id': first['next_page_id']}
    ).json()

    # Assert
    assert [event['target_name'] for event in first['items']] == [
        'THIRD_KEY',
        'SECOND_KEY',
    ]
    assert [event['target_name'] for event in second['items']] == ['FIRST_KEY']
    assert second['next_page_id'] is None


@pytest.mark.asyncio
@pytest.mark.parametrize('filters', [{}, {'search': 'STRIPE', 'outcome': 'success'}])
async def test_an_export_has_the_events_of_the_list_in_the_same_order(audit, filters):
    # Arrange
    _record_secret_history(audit)
    listed = _events(audit, **filters)

    # Act
    exported = _exported_events(audit, **filters)

    # Assert: one event per line, with the fields of the API.
    assert listed
    assert exported == listed


@pytest.mark.asyncio
async def test_a_csv_export_has_a_row_for_each_event_under_the_fields_of_the_api(
    audit,
):
    # Arrange
    _create_secret(audit)
    audit.client.delete(f'{audit.base}/secrets/STRIPE_KEY')
    listed = _events(audit)

    # Act
    rows = _exported_rows(audit)

    # Assert: a list or an object is JSON in its cell, and nothing is an empty
    # cell.
    assert [
        {
            name: json.loads(cell) if name in ('changes', 'metadata') else cell or None
            for name, cell in row.items()
        }
        for row in rows
    ] == listed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('file_format', 'media_type'),
    [('csv', 'text/csv'), ('ndjson', 'application/x-ndjson')],
)
async def test_an_export_is_downloaded_as_a_file_of_its_format(
    audit, file_format, media_type
):
    # Act
    exported = _export(audit, format=file_format)

    # Assert
    assert exported.headers['content-type'].startswith(media_type)
    assert re.fullmatch(
        rf'attachment; filename="audit_log_export_\d{{8}}_\d{{6}}\.{file_format}"',
        exported.headers['content-disposition'],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('params', [{}, {'format': 'xlsx'}])
async def test_an_export_with_no_format_or_an_unknown_one_is_rejected(audit, params):
    # Act
    response = audit.client.get(f'{audit.base}/audit-events/export', params=params)

    # Assert
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_a_csv_cell_that_starts_like_a_formula_is_exported_as_text(audit):
    # Arrange: a request can carry any User-Agent.
    audit.client.post(
        f'{audit.base}/secrets',
        json={'name': 'STRIPE_KEY', 'value': SECRET_VALUE},
        headers={'User-Agent': '=HYPERLINK("https://example.com")'},
    )

    # Act
    (row,) = _exported_rows(audit)

    # Assert
    assert row['user_agent'] == '\'=HYPERLINK("https://example.com")'


@pytest.mark.asyncio
async def test_an_export_reads_the_events_past_its_first_batch(audit, monkeypatch):
    # Arrange: five events, read two at a time.
    monkeypatch.setattr(audit_events, 'EXPORT_BATCH_SIZE', 2)
    names = ['FIRST_KEY', 'SECOND_KEY', 'THIRD_KEY', 'FOURTH_KEY', 'FIFTH_KEY']
    for name in names:
        _create_secret(audit, name)

    # Act
    rows = _exported_rows(audit)

    # Assert: every event once, newest first, under one header.
    assert [row['target_name'] for row in rows] == names[::-1]


@pytest.mark.asyncio
async def test_an_export_stops_at_the_most_events_a_file_holds(audit, monkeypatch):
    # Arrange: five events, and a file that holds four.
    monkeypatch.setattr(audit_events, 'EXPORT_BATCH_SIZE', 2)
    monkeypatch.setattr(audit_events, 'EXPORT_MAX_EVENTS', 4)
    for name in ('FIRST_KEY', 'SECOND_KEY', 'THIRD_KEY', 'FOURTH_KEY', 'FIFTH_KEY'):
        _create_secret(audit, name)

    # Act
    exported = _exported_events(audit)

    # Assert: the four newest.
    assert [event['target_name'] for event in exported] == [
        'FIFTH_KEY',
        'FOURTH_KEY',
        'THIRD_KEY',
        'SECOND_KEY',
    ]


@pytest.mark.asyncio
async def test_an_export_is_recorded_with_who_made_it_and_the_filters_it_used(audit):
    # Act
    _export(
        audit,
        format='csv',
        category='secret',
        occurred_at__gte='2026-12-01T00:00:00+00:00',
    )

    # Assert
    (event,) = _events(audit)
    assert (event['action'], event['category']) == ('audit_log.exported', 'audit_log')
    assert (event['actor_email'], event['actor_role']) == ('alice@acme.org', 'admin')
    assert event['metadata'] == {
        'format': 'csv',
        'filters': {
            'category': 'secret',
            'occurred_at__gte': '2026-12-01T00:00:00+00:00',
        },
    }


@pytest.mark.asyncio
async def test_an_export_of_a_secret_history_has_only_the_events_of_that_secret(
    audit,
):
    # Arrange
    _create_secret(audit, 'STRIPE_KEY')
    _create_secret(audit, 'OPENAI_KEY')
    _rename_secret(audit, 'STRIPE_KEY', 'STRIPE_LIVE_KEY')
    listed = _events(audit, secret_history='STRIPE_LIVE_KEY')

    # Act
    exported = _exported_events(audit, secret_history='STRIPE_LIVE_KEY')

    # Assert
    assert [(event['action'], event['target_name']) for event in exported] == [
        ('org.secret.updated', 'STRIPE_LIVE_KEY'),
        ('org.secret.created', 'STRIPE_KEY'),
    ]
    assert exported == listed
    (export,) = _events(audit, action='audit_log.exported')
    assert export['metadata'] == {
        'format': 'ndjson',
        'filters': {'secret_history': 'STRIPE_LIVE_KEY'},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize('file_format', ['csv', 'ndjson'])
async def test_an_export_never_holds_a_secret_value_or_a_description(
    audit, file_format
):
    # Arrange
    _create_secret(audit, description=DESCRIPTION)
    audit.client.put(
        f'{audit.base}/secrets/STRIPE_KEY', json={'description': f'new {DESCRIPTION}'}
    )
    _replace_value(audit, 'STRIPE_KEY', f'new {SECRET_VALUE}')

    # Act
    exported = _export(audit, format=file_format).text

    # Assert
    assert 'org.secret.value_replaced' in exported
    assert SECRET_VALUE not in exported
    assert DESCRIPTION not in exported


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('role', 'status_code'), [('owner', 200), ('admin', 200), ('member', 403)]
)
async def test_only_owners_and_admins_can_export_the_audit_log(
    audit, role, status_code
):
    # Arrange
    audit.role.name = role

    # Act
    response = audit.client.get(
        f'{audit.base}/audit-events/export', params={'format': 'csv'}
    )

    # Assert
    assert response.status_code == status_code


@pytest.mark.asyncio
@pytest.mark.parametrize('url', [ORG_EXPORT_URL, INSTANCE_EXPORT_URL])
async def test_the_audit_log_cannot_be_exported_while_it_is_turned_off(audit, url):
    # Arrange
    _sign_in_as_super_admin(audit)
    audit.flag.return_value = False

    # Act
    response = audit.client.get(
        url.format(org_id=audit.org_id), params={'format': 'csv'}
    )

    # Assert
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_a_super_admin_exports_the_events_of_every_org_and_of_the_instance(
    audit, create_org
):
    # Arrange: a change in each of two orgs, then an instance-wide one.
    other_org = create_org(name='Beta')
    _create_secret(audit)
    audit.client.post(
        f'/api/organizations/{other_org.id}/secrets',
        json={'name': 'BETA_KEY', 'value': SECRET_VALUE},
    )
    _sign_in_as_super_admin(audit)
    audit.client.put(RETENTION_URL, json={'retention_days': 30})
    listed = _instance_events(audit)

    # Act
    exported = _exported_events(audit, INSTANCE_EXPORT_URL)

    # Assert: the events of the list, each with its organization.
    assert [event['org_id'] for event in exported] == [
        None,
        str(other_org.id),
        str(audit.org_id),
    ]
    assert exported == listed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('filters', 'actions'),
    [
        ({'instance_only': True}, ['instance.audit_log_retention.updated']),
        (
            {'actor_role': 'admin', 'action': 'org.secret.deleted'},
            ['org.secret.deleted'],
        ),
    ],
)
async def test_an_instance_export_can_be_narrowed(audit, filters, actions):
    # Arrange: an Admin creates and deletes a secret, a Super Admin changes the
    # retention.
    _create_secret(audit)
    audit.client.delete(f'{audit.base}/secrets/STRIPE_KEY')
    _sign_in_as_super_admin(audit)
    audit.client.put(RETENTION_URL, json={'retention_days': 30})

    # Act
    exported = _exported_events(audit, INSTANCE_EXPORT_URL, **filters)

    # Assert
    assert [event['action'] for event in exported] == actions


@pytest.mark.asyncio
async def test_an_instance_export_can_be_narrowed_to_one_org(audit, create_org):
    # Arrange
    other_org = create_org()
    _create_secret(audit)
    audit.client.post(
        f'/api/organizations/{other_org.id}/secrets',
        json={'name': 'BETA_KEY', 'value': SECRET_VALUE},
    )
    _sign_in_as_super_admin(audit)

    # Act
    exported = _exported_events(audit, INSTANCE_EXPORT_URL, org_id=str(other_org.id))

    # Assert
    assert [event['target_name'] for event in exported] == ['BETA_KEY']


@pytest.mark.asyncio
async def test_an_instance_export_is_recorded_as_an_instance_wide_event(audit):
    # Arrange
    _sign_in_as_super_admin(audit)

    # Act: narrowed to one organization.
    _export(audit, INSTANCE_EXPORT_URL, format='ndjson', org_id=str(audit.org_id))

    # Assert: it belongs to no organization, and names the one it was narrowed to.
    (event,) = await _stored_events(audit)
    assert event.action == 'audit_log.exported'
    assert event.org_id is None
    assert (event.actor_email, event.actor_role) == ('alice@acme.org', 'superadmin')
    assert event.event_metadata == {
        'format': 'ndjson',
        'filters': {'org_id': str(audit.org_id)},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize('role', ['owner', 'admin'])
async def test_an_org_owner_or_admin_cannot_export_the_instance_audit_log(audit, role):
    # Arrange: the signed-in user has an org role and no instance role.
    audit.role.name = role

    # Act
    response = audit.client.get(INSTANCE_EXPORT_URL, params={'format': 'csv'})

    # Assert
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_a_super_admin_with_no_role_in_the_org_is_recorded_as_superadmin(
    audit,
):
    # Arrange: a Super Admin who is not a member of the org.
    audit.role_lookup.return_value = None
    _sign_in_as_super_admin(audit)

    # Act: the instance role does not manage org secrets, so this is refused.
    audit.client.post(
        f'{audit.base}/secrets', json={'name': 'STRIPE_KEY', 'value': SECRET_VALUE}
    )

    # Assert
    (event,) = await _stored_events(audit)
    assert (event.outcome, event.actor_role) == ('denied', 'superadmin')


@pytest.mark.asyncio
async def test_a_super_admin_who_is_an_admin_of_the_org_keeps_the_org_role(audit):
    # Arrange
    _sign_in_as_super_admin(audit)

    # Act
    _create_secret(audit)

    # Assert
    (event,) = _events(audit)
    assert event['actor_role'] == 'admin'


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
async def test_the_maintenance_run_removes_conversation_audit_events_older_than_the_retention(
    audit, maintenance_run, async_session_maker
):
    # Arrange: who opened a service account's conversation, once past the
    # default retention and once within it.
    async with async_session_maker() as session:
        session.add_all(
            ConversationAuditEvent(
                conversation_id='conversation-1',
                org_id=audit.org_id,
                event_type='opened',
                user_id=uuid4(),
                user_email=email,
                created_at=datetime.now(UTC) - timedelta(days=days),
            )
            for email, days in (('left@acme.org', 400), ('dev@acme.org', 20))
        )
        await session.commit()

    # Act
    await maintenance_run()

    # Assert
    async with async_session_maker() as session:
        kept = (await session.scalars(select(ConversationAuditEvent.user_email))).all()
    assert kept == ['dev@acme.org']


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
    # The recorder looks an account up when it is given only the account's ID.
    monkeypatch.setattr(
        'server.services.audit_service.a_session_maker', async_session_maker
    )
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
        audit_events.admin_audit_events_router,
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
    del event['event_id'], event['occurred_at'], event['request_id']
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
    del event['event_id'], event['occurred_at'], event['request_id']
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

    # Assert: the switch that was turned off shows its old and new value too.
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
        {'field': 'enable_shared_conversation_discovery', 'old': True, 'new': False},
        {'field': 'name', 'old': 'Acme', 'new': 'Acme Corp'},
    ]


@pytest.mark.asyncio
async def test_saving_the_name_an_org_already_has_records_nothing(team):
    # Act
    response = team.client.patch(team.base, json={'name': 'Acme'})

    # Assert
    assert response.status_code == 200
    assert _events(team) == []


def _delete_org(team, monkeypatch):
    """Delete the team's org through its route, as its Owner.

    Deleting an org deletes its memberships, so afterwards neither the org's
    name nor the Owner's role can be read.
    """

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
    return team.client.delete(team.base)


@pytest.mark.asyncio
async def test_a_deleted_org_keeps_its_name_and_its_owner_in_the_event(
    team, monkeypatch
):
    # Act
    response = _delete_org(team, monkeypatch)

    # Assert
    assert response.status_code == 200, response.text
    (event,) = await _stored_org_events(team, team.org.id)
    assert event.action == 'org.deleted'
    assert (event.org_name, event.target_name) == ('Acme', 'Acme')
    assert (event.actor_email, event.actor_role) == ('olivia@acme.org', 'owner')


@pytest.mark.asyncio
async def test_a_super_admin_still_sees_the_name_of_a_deleted_org(team, monkeypatch):
    # Arrange
    _delete_org(team, monkeypatch)
    team.session.user = team.create_user(email='root@acme.org')
    monkeypatch.setattr(
        'server.auth.authorization.get_user_super_role',
        AsyncMock(return_value=SimpleNamespace(name='admin')),
    )

    # Act
    response = team.client.get(INSTANCE_URL)

    # Assert
    assert response.status_code == 200, response.text
    assert [
        (event['action'], event['org_name']) for event in response.json()['items']
    ] == [('org.deleted', 'Acme')]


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


def _member_with_the_org_selected(team):
    """A Member whose selected organization is the team's."""
    ann = team.create_user(email='ann@acme.org', current_org_id=team.org.id)
    team.join(ann, 'member')
    return ann


@pytest.mark.asyncio
async def test_a_sign_in_records_who_signed_in_through_which_provider(team):
    # Arrange: the request that signs Ann in has no session to read her from.
    ann = _member_with_the_org_selected(team)
    team.session.user = None

    # Act
    await record_auth_event(
        _sign_in_request(),
        'auth.login.succeeded',
        ann,
        signing_in=True,
        provider='Okta',
    )

    # Assert
    team.session.user = team.owner
    (event,) = _events(team)
    del event['event_id'], event['occurred_at'], event['request_id']
    assert event == {
        'action': 'auth.login.succeeded',
        'category': 'auth',
        'outcome': 'success',
        'actor_type': 'user',
        'actor_user_id': str(ann.id),
        'actor_email': 'ann@acme.org',
        'actor_role': 'member',
        'auth_method': None,
        'target_type': 'user',
        'target_id': str(ann.id),
        'target_name': 'ann@acme.org',
        'changes': [],
        'metadata': {'identity_provider': 'Okta'},
        'ip': '203.0.113.9',
        'user_agent': 'audit-test/1.0',
        'source': 'app',
    }


@pytest.mark.asyncio
async def test_a_refused_sign_in_has_no_actor_and_names_the_account(team):
    # Arrange: only the account's ID is known when the sign-in is refused.
    ann = _member_with_the_org_selected(team)

    # Act
    await record_sign_in_refused(
        _sign_in_request(), 'Okta', 'account_disabled', user_id=str(ann.id)
    )

    # Assert
    (event,) = _events(team)
    del event['event_id'], event['occurred_at'], event['request_id']
    assert event == {
        'action': 'auth.login.failed',
        'category': 'auth',
        'outcome': 'failure',
        'actor_type': 'anonymous',
        'actor_user_id': None,
        'actor_email': None,
        'actor_role': None,
        'auth_method': None,
        'target_type': 'user',
        'target_id': str(ann.id),
        'target_name': 'ann@acme.org',
        'changes': [],
        'metadata': {'identity_provider': 'Okta', 'reason': 'account_disabled'},
        'ip': '203.0.113.9',
        'user_agent': 'audit-test/1.0',
        'source': 'app',
    }


@pytest.mark.asyncio
async def test_a_refused_sign_in_for_an_unknown_email_belongs_to_no_org(team):
    # Act
    await record_sign_in_refused(
        _sign_in_request(),
        'Login with Password',
        'invalid_credentials',
        email='nobody@acme.org',
    )

    # Assert: no org lists the event, and it names the email that was tried.
    assert _events(team) == []
    (stored,) = await _stored_org_events(team, None)
    assert (stored.action, stored.target_id, stored.target_name) == (
        'auth.login.failed',
        None,
        'nobody@acme.org',
    )


@pytest.mark.asyncio
async def test_signing_out_is_recorded(team):
    # Arrange
    ann = _member_with_the_org_selected(team)
    team.session.user = ann

    # Act
    await record_sign_out(_sign_in_request(), str(ann.id))

    # Assert
    team.session.user = team.owner
    (event,) = _events(team)
    assert (event['action'], event['outcome']) == ('auth.logout', 'success')
    assert (event['actor_email'], event['auth_method']) == ('ann@acme.org', 'session')
    assert (event['target_type'], event['target_name']) == ('user', 'ann@acme.org')


# Sign-ins that fail inside Keycloak, read from the events it saves.


@pytest.fixture
def keycloak(monkeypatch):
    """Keycloak's saved events, served as its Admin REST API serves them: the
    asked type only, from ``dateFrom`` on, newest first, a page at a time.
    """
    saved = SimpleNamespace(events=[], queries=[])

    async def a_get_events(query):
        saved.queries.append(query)
        matching = sorted(
            (
                event
                for event in saved.events
                if event['type'] == query['type'] and event['time'] >= query['dateFrom']
            ),
            key=lambda event: event['time'],
            reverse=True,
        )
        return matching[query['first'] : query['first'] + query['max']]

    monkeypatch.setattr(
        keycloak_sign_in_events,
        'get_keycloak_admin',
        lambda: SimpleNamespace(a_get_events=a_get_events),
    )
    return saved


def _keycloak_event(minutes_ago=5, **fields):
    """A sign-in event as Keycloak saves it: by default, a wrong password."""
    at = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=minutes_ago)
    return {
        'id': str(uuid4()),
        'time': int(at.timestamp() * 1000),
        'type': 'LOGIN_ERROR',
        'realmId': 'allhands',
        'clientId': 'allhands',
        'ipAddress': '198.51.100.7',
        'error': 'invalid_user_credentials',
        'details': {'username': 'ann@acme.org'},
    } | fields


@pytest.mark.asyncio
async def test_a_sign_in_that_fails_inside_keycloak_is_recorded_for_the_account(
    team, keycloak
):
    # Arrange: Ann types a wrong password on Keycloak's own sign-in page.
    ann = _member_with_the_org_selected(team)
    failure = _keycloak_event(userId=str(ann.id))
    keycloak.events.append(failure)

    # Act
    await keycloak_sign_in_events.sync_keycloak_sign_in_failures()

    # Assert: the event has Keycloak's own ID, time and address.
    (event,) = _events(team)
    occurred_at = datetime.fromisoformat(event.pop('occurred_at'))
    assert occurred_at == datetime.fromtimestamp(failure['time'] / 1000, UTC)
    assert event == {
        'event_id': failure['id'],
        'action': 'auth.login.failed',
        'category': 'auth',
        'outcome': 'failure',
        'actor_type': 'anonymous',
        'actor_user_id': None,
        'actor_email': None,
        'actor_role': None,
        'auth_method': None,
        'target_type': 'user',
        'target_id': str(ann.id),
        'target_name': 'ann@acme.org',
        'changes': [],
        'metadata': {
            'identity_provider': 'keycloak',
            'reason': 'invalid_user_credentials',
        },
        'ip': '198.51.100.7',
        'user_agent': None,
        'request_id': None,
        'source': 'keycloak',
    }


@pytest.mark.asyncio
async def test_a_keycloak_failure_for_an_unknown_user_belongs_to_no_org(team, keycloak):
    # Arrange: Keycloak names no account, only the username that was typed.
    keycloak.events.append(
        _keycloak_event(error='user_not_found', details={'username': 'nobody@acme.org'})
    )

    # Act
    await keycloak_sign_in_events.sync_keycloak_sign_in_failures()

    # Assert: no org lists the event, and it names what was typed.
    assert _events(team) == []
    (stored,) = await _stored_org_events(team, None)
    assert (stored.target_id, stored.target_name, stored.event_metadata) == (
        None,
        'nobody@acme.org',
        {'identity_provider': 'keycloak', 'reason': 'user_not_found'},
    )


@pytest.mark.asyncio
async def test_a_keycloak_failure_that_is_read_twice_is_recorded_once(
    team, keycloak, audit_stream
):
    # Arrange
    ann = _member_with_the_org_selected(team)
    keycloak.events.append(_keycloak_event(userId=str(ann.id)))

    # Act: the second read gets the same event from Keycloak again.
    await keycloak_sign_in_events.sync_keycloak_sign_in_failures()
    await keycloak_sign_in_events.sync_keycloak_sign_in_failures()

    # Assert: one event in the Audit Log and one line on the audit stream.
    assert len(_events(team)) == 1
    assert len([line for line in audit_stream.records if line.name == 'audit']) == 1


@pytest.mark.asyncio
async def test_a_sign_in_that_succeeds_inside_keycloak_is_not_recorded(team, keycloak):
    # Arrange: the app records a successful sign-in itself, when Ann comes back.
    ann = _member_with_the_org_selected(team)
    keycloak.events.append(
        _keycloak_event(type='LOGIN', userId=str(ann.id), error=None)
    )

    # Act
    await keycloak_sign_in_events.sync_keycloak_sign_in_failures()

    # Assert
    assert _events(team) == []


@pytest.mark.asyncio
async def test_a_read_starts_just_before_the_newest_keycloak_failure_recorded(
    team, keycloak
):
    # Arrange
    failure = _keycloak_event()
    keycloak.events.append(failure)
    await keycloak_sign_in_events.sync_keycloak_sign_in_failures()

    # Act
    await keycloak_sign_in_events.sync_keycloak_sign_in_failures()

    # Assert: the first read goes back a week, the next one a minute.
    first, second = (query['dateFrom'] for query in keycloak.queries)
    week_ago = (datetime.now(UTC) - timedelta(days=7)).timestamp() * 1000
    assert first == pytest.approx(week_ago, abs=60_000)
    assert second == failure['time'] - 60_000


@pytest.mark.asyncio
async def test_keycloak_failures_beyond_one_page_are_all_recorded(
    team, keycloak, monkeypatch
):
    # Arrange: three failures, which Keycloak serves two to a page.
    monkeypatch.setattr(keycloak_sign_in_events, 'PAGE_SIZE', 2)
    keycloak.events.extend(
        _keycloak_event(minutes_ago, details={'username': f'{name}@acme.org'})
        for minutes_ago, name in ((3, 'first'), (2, 'second'), (1, 'third'))
    )

    # Act
    await keycloak_sign_in_events.sync_keycloak_sign_in_failures()

    # Assert: the oldest is recorded first.
    stored = await _stored_org_events(team, None)
    assert [event.target_name for event in stored] == [
        'first@acme.org',
        'second@acme.org',
        'third@acme.org',
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'forwarded_for',
    ['203.0.113.7', '203.0.113.7, 172.18.0.3'],
    ids=['proxy', 'https-then-proxy'],
)
async def test_a_compose_install_records_the_callers_address_not_the_proxys(
    audit, forwarded_for
):
    # Act
    _create_secret_through_compose(
        audit, peer='172.18.0.5', forwarded_for=forwarded_for
    )

    # Assert
    (event,) = _events(audit)
    assert event['ip'] == '203.0.113.7'


@pytest.mark.asyncio
async def test_a_compose_install_ignores_a_forwarded_address_from_outside_its_proxies(
    audit,
):
    # Act
    _create_secret_through_compose(
        audit, peer='198.51.100.9', forwarded_for='203.0.113.7'
    )

    # Assert
    (event,) = _events(audit)
    assert event['ip'] == '198.51.100.9'


# Organization settings and budgets.

ORG_LLM_KEY = 'sk-canary-org-llm-key'


def _save_org_defaults(team, **settings):
    response = team.client.patch(f'{team.base}/settings', json=settings)
    assert response.status_code == 200, response.text


@pytest.fixture
def session_org(team, monkeypatch):
    """``team``, for the routes that take the org from the session, not the path.

    The app settings service runs on the test database, in one session that is
    committed when the request ends, as its injector does.
    """
    user_auth = MagicMock(spec=SaasUserAuth)
    user_auth.get_effective_org_id = AsyncMock(return_value=team.org.id)
    user_auth.get_target_org_id_for_permission_check = AsyncMock(
        return_value=team.org.id
    )
    for module in ('server.auth.org_context', 'server.routes.orgs'):
        monkeypatch.setattr(
            f'{module}.get_user_auth', AsyncMock(return_value=user_auth)
        )

    async def app_settings_service():
        async with team.session_maker() as session:
            yield OrgAppSettingsService(
                store=OrgAppSettingsStore(db_session=session),
                user_context=SimpleNamespace(
                    get_user_id=AsyncMock(return_value=str(team.owner.id)),
                    user_auth=user_auth,
                ),
            )
            await session.commit()

    team.client.app.dependency_overrides[orgs._org_app_settings_injector.depends] = (
        app_settings_service
    )
    return team


@pytest.fixture
def budgets(team, monkeypatch):
    """``team`` with the budget service on the test database.

    The service runs in one session that is committed when the request ends,
    as its injector does. Only its steps that reach LiteLLM are replaced.
    """
    monkeypatch.setattr(
        'storage.lite_llm_manager.is_litellm_enabled', AsyncMock(return_value=True)
    )
    for step, result in {
        '_begin_budget_edit': None,
        '_sync_litellm_budgets': None,
        '_get_financial_snapshot': BudgetFinancialSnapshotResult(
            snapshot=None, status='unavailable'
        ),
    }.items():
        monkeypatch.setattr(OrgBudgetService, step, AsyncMock(return_value=result))

    async def budget_service():
        async with team.session_maker() as session:
            yield OrgBudgetService(db_session=session)
            await session.commit()

    team.client.app.dependency_overrides[orgs._org_budget_service_injector.depends] = (
        budget_service
    )
    team.budget_url = f'{team.base}/budgets'
    team.member_budget_url = f'{team.base}/budgets/overrides/{team.member.id}'
    return team


@pytest.mark.asyncio
async def test_changing_the_default_model_records_the_old_and_new_model(team):
    # Arrange
    _save_org_defaults(
        team, agent_settings_diff={'llm': {'model': 'anthropic/claude-sonnet-4'}}
    )

    # Act
    _save_org_defaults(
        team,
        agent_settings_diff={'llm': {'model': 'openai/gpt-5', 'api_key': ORG_LLM_KEY}},
    )

    # Assert: the API key is named, without a value.
    event = _events(team)[0]
    assert event['action'] == 'org.updated'
    assert (event['target_type'], event['target_id'], event['target_name']) == (
        'org',
        str(team.org.id),
        'Acme',
    )
    assert (event['actor_email'], event['actor_role']) == ('olivia@acme.org', 'owner')
    assert {
        'field': 'agent_settings.llm.model',
        'old': 'anthropic/claude-sonnet-4',
        'new': 'openai/gpt-5',
    } in event['changes']
    assert {'field': 'llm_api_key'} in event['changes']


@pytest.mark.asyncio
async def test_saving_the_org_settings_it_already_has_records_nothing(team):
    # Arrange
    settings = {
        'agent_settings_diff': {
            'llm': {'model': 'openai/gpt-5', 'api_key': ORG_LLM_KEY}
        },
        'conversation_settings_diff': {'confirmation_mode': True},
    }
    _save_org_defaults(team, **settings)
    recorded = len(_events(team))

    # Act
    _save_org_defaults(team, **settings)

    # Assert
    assert len(_events(team)) == recorded == 1


@pytest.mark.asyncio
async def test_an_org_api_key_is_never_recorded(team, audit_stream):
    # Arrange
    audit_stream.set_level(logging.DEBUG)

    # Act
    _save_org_defaults(
        team,
        agent_settings_diff={'llm': {'model': 'openai/gpt-5', 'api_key': ORG_LLM_KEY}},
        search_api_key=SECRET_VALUE,
    )

    # Assert: the table, the API and the log stream each hold the event, and
    # none of them holds a key.
    async with team.session_maker() as session:
        rows = await session.scalars(
            text('SELECT row_to_json(event)::text FROM audit_event event')
        )
        stored = ''.join(rows)
    listed = json.dumps(_events(team))
    logged = json.dumps([vars(line) for line in audit_stream.records], default=str)
    for recorded in (stored, listed, logged):
        assert 'search_api_key' in recorded
        assert ORG_LLM_KEY not in recorded
        assert SECRET_VALUE not in recorded


@pytest.mark.asyncio
async def test_the_legacy_llm_route_records_the_same_org_update(session_org):
    # Act
    response = session_org.client.post(
        '/api/organizations/llm',
        json={'agent_settings_diff': {'llm': {'model': 'openai/gpt-5'}}},
    )

    # Assert
    assert response.status_code == 200, response.text
    (event,) = _events(session_org)
    assert (event['action'], event['target_name']) == ('org.updated', 'Acme')
    assert 'agent_settings.llm.model' in [
        change['field'] for change in event['changes']
    ]


@pytest.mark.asyncio
async def test_app_settings_are_recorded_with_their_old_and_new_values(session_org):
    # Act
    response = session_org.client.post(
        '/api/organizations/app',
        json={
            'enable_proactive_conversation_starters': False,
            'max_budget_per_task': 5,
        },
    )

    # Assert
    assert response.status_code == 200, response.text
    (event,) = _events(session_org)
    assert (event['action'], event['target_name']) == ('org.updated', 'Acme')
    assert event['changes'] == [
        {'field': 'enable_proactive_conversation_starters', 'old': True, 'new': False},
        {'field': 'max_budget_per_task', 'old': None, 'new': 5.0},
    ]


@pytest.mark.asyncio
async def test_changing_the_budget_records_the_old_and_new_values(budgets):
    # Arrange
    budgets.client.patch(budgets.budget_url, json={'monthly_limit': 500})

    # Act
    response = budgets.client.patch(
        budgets.budget_url,
        json={'monthly_limit': 800, 'limit_reached_instructions': 'Ask finance'},
    )

    # Assert: the instructions are free text, so they are named only.
    assert response.status_code == 200, response.text
    event = _events(budgets)[0]
    assert (event['action'], event['category']) == ('org.budget.updated', 'budget')
    assert (event['target_type'], event['target_id'], event['target_name']) == (
        'org_budget',
        str(budgets.org.id),
        'Organization budget',
    )
    assert event['changes'] == [
        {'field': 'limit_reached_instructions'},
        {'field': 'monthly_limit', 'old': 500.0, 'new': 800.0},
    ]


@pytest.mark.asyncio
async def test_saving_the_budget_it_already_has_records_nothing(budgets):
    # Arrange
    budgets.client.patch(budgets.budget_url, json={'monthly_limit': 500})

    # Act
    response = budgets.client.patch(
        budgets.budget_url, json={'monthly_limit': 500, 'reset_day': 1}
    )

    # Assert
    assert response.status_code == 200, response.text
    assert len(_events(budgets)) == 1


@pytest.mark.asyncio
async def test_a_budget_change_is_saved_before_it_is_recorded(budgets, monkeypatch):
    # Arrange: read the stored limit at the moment the event is recorded.
    stored = []

    async def record(*args, **kwargs):
        async with budgets.session_maker() as session:
            stored.append(
                await session.scalar(
                    text('SELECT monthly_limit FROM org_budget_settings')
                )
            )

    monkeypatch.setattr('server.routes.orgs.record_audit_event', record)

    # Act
    budgets.client.patch(budgets.budget_url, json={'monthly_limit': 500})

    # Assert
    assert stored == [500.0]


@pytest.mark.asyncio
async def test_a_rejected_budget_change_records_nothing(budgets, monkeypatch):
    # Arrange
    monkeypatch.setattr(
        OrgBudgetService,
        'update_budget_settings',
        AsyncMock(side_effect=BudgetChangeRejectedError()),
    )

    # Act
    response = budgets.client.patch(budgets.budget_url, json={'monthly_limit': 500})

    # Assert
    assert response.status_code == 503
    assert _events(budgets) == []


@pytest.mark.asyncio
async def test_setting_a_member_budget_records_the_member_and_the_limit(budgets):
    # Arrange
    budgets.client.put(
        budgets.member_budget_url, json={'monthly_limit': 50, 'is_disabled': False}
    )

    # Act
    response = budgets.client.put(
        budgets.member_budget_url, json={'monthly_limit': 80, 'is_disabled': False}
    )

    # Assert
    assert response.status_code == 200, response.text
    event = _events(budgets)[0]
    assert event['action'] == 'org.budget.override.set'
    assert (event['target_type'], event['target_id'], event['target_name']) == (
        'org_budget_override',
        str(budgets.member.id),
        'mark@acme.org',
    )
    assert event['changes'] == [{'field': 'monthly_limit', 'old': 50.0, 'new': 80.0}]


@pytest.mark.asyncio
async def test_removing_a_member_budget_records_what_it_was(budgets):
    # Arrange
    budgets.client.put(
        budgets.member_budget_url, json={'monthly_limit': 50, 'is_disabled': False}
    )

    # Act
    response = budgets.client.delete(budgets.member_budget_url)

    # Assert
    assert response.status_code == 204, response.text
    event = _events(budgets)[0]
    assert (event['action'], event['target_name']) == (
        'org.budget.override.removed',
        'mark@acme.org',
    )
    assert event['changes'] == [
        {'field': 'is_disabled', 'old': False, 'new': None},
        {'field': 'monthly_limit', 'old': 50.0, 'new': None},
    ]


@pytest.mark.asyncio
async def test_removing_a_member_budget_that_is_not_set_records_nothing(budgets):
    # Act
    response = budgets.client.delete(budgets.member_budget_url)

    # Assert
    assert response.status_code == 204, response.text
    assert _events(budgets) == []


# Instance admin: what a Super Admin does to users, organizations and the instance.

INSTANCE_STORES = (
    'audit_event_store',
    'auth_provider_store',
    'auth_provider_user_store',
    'feature_flag_store',
    'instance_operational_settings',
    'instance_settings_store',
    'oauth_token_store',
    'org_member_store',
    'org_store',
    'role_store',
    'user_store',
)
PROVIDERS_URL = '/api/admin/oauth-providers'
FLAGS_URL = '/api/admin/feature-flags'
CLIENT_SECRET = 'canary-client-secret'
LOGO = (
    'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42m'
    'NkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=='
)
OKTA = {
    'kind': 'OAuthProviderDetails',
    'provider_type': 'enterprise_sso',
    'client_id': 'okta-client',
    'client_secret': CLIENT_SECRET,
    'token_url': 'https://acme.okta.com/token',
}


@pytest.fixture
async def instance(
    monkeypatch, async_session_maker, session_maker, create_org, create_user
):
    """A Super Admin, signed in with a browser, and an org with one Member.

    The routes run on the test database. Only what leaves the server is
    replaced: LiteLLM, Keycloak, the identity provider behind an account, the
    license and runtime-api.
    """
    for module in INSTANCE_STORES:
        monkeypatch.setattr(f'storage.{module}.a_session_maker', async_session_maker)
    for module in (
        'instance_admin',
        'oauth_providers_admin',
        'quota',
        'super_admins',
        'warm_runtimes',
    ):
        monkeypatch.setattr(
            f'server.routes.{module}.a_session_maker', async_session_maker
        )
    monkeypatch.setattr(
        'server.gitlab_relay.org_targets.a_session_maker', async_session_maker
    )
    monkeypatch.setenv('SANDBOX_REMOTE_RUNTIME_API_URL', 'http://runtime-api')
    monkeypatch.setenv('SANDBOX_API_KEY', API_KEY)
    runtime_api = create_fake_runtime_api()
    jwt = JwtService(
        keys=[EncryptionKey(kid='test', key=SecretStr('test-key'), active=True)]
    )
    monkeypatch.setattr('storage.encrypt_utils.get_jwt_service', lambda: jwt)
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
    org = create_org(name='Acme')
    root = create_user(email='root@acme.org', role_id=roles['admin'])
    member = create_user(email='mark@acme.org')
    with session_maker() as session:
        session.add(
            OrgMember(
                org_id=org.id,
                user_id=member.id,
                role_id=roles['member'],
                llm_api_key='sk-member',
                status='active',
            )
        )
        session.commit()

    user_auth = MagicMock(spec=SaasUserAuth)
    user_auth.get_auth_type.return_value = AuthType.COOKIE
    user_auth.get_user_email = AsyncMock(return_value=root.email)
    user_auth.is_service_account.return_value = False
    user_auth.get_target_org_id_for_permission_check = AsyncMock(return_value=None)
    for module in ('server.services.audit_service', 'server.auth.org_context'):
        monkeypatch.setattr(
            f'{module}.get_user_auth', AsyncMock(return_value=user_auth)
        )
    litellm_settings = SimpleNamespace(
        agent_settings=SimpleNamespace(
            llm=SimpleNamespace(api_key=SecretStr('sk-member'))
        )
    )
    for target, replacement in {
        'server.auth.authorization.get_user_super_role': AsyncMock(
            return_value=SimpleNamespace(name='admin')
        ),
        'server.routes.admin_users.AdminUserLifecycleService': lambda: (
            AdminUserLifecycleService(
                session_factory=async_session_maker, remote=AsyncMock()
            )
        ),
        'server.services.org_member_service.LiteLlmManager.remove_user_from_team': AsyncMock(),
        'server.routes.instance_admin.LiteLlmManager.delete_user': AsyncMock(),
        'server.routes.instance_admin.TokenManager.delete_keycloak_user': AsyncMock(),
        'storage.org_service.OrgService.create_litellm_integration': AsyncMock(
            return_value=litellm_settings
        ),
        'server.routes.oauth_providers_admin.check_sso_licensed': MagicMock(),
        'server.routes.oauth_providers_admin.invalidate_user_id_cache': AsyncMock(),
        'server.routes.warm_runtimes.warm_runtime_admin_service': (
            WarmRuntimeAdminService(transport=httpx.ASGITransport(app=runtime_api))
        ),
    }.items():
        monkeypatch.setattr(target, replacement)

    async def model_service():
        async with async_session_maker() as session:
            yield VerifiedModelService(session)

    app = FastAPI()
    for router in (
        admin_user_router,
        super_admin_router,
        admin_users_router,
        instance_admin_router,
        oauth_provider_admin_router,
        feature_flag_router,
        quota_admin_router,
        gitlab_relay_admin_router,
        warm_runtime_admin_router,
        model_catalog_router,
    ):
        app.include_router(router)
    app.dependency_overrides[get_user_id] = lambda: str(root.id)
    # The model catalog admits its admins by email domain, not by super role.
    app.dependency_overrides[get_admin_user_id] = lambda: str(root.id)
    app.dependency_overrides[verified_model_store_dependency] = model_service
    with TestClient(app, headers={'User-Agent': 'audit-test/1.0'}) as client:
        yield SimpleNamespace(
            client=client,
            org=org,
            root=root,
            member=member,
            create_org=create_org,
            create_user=create_user,
            session_maker=async_session_maker,
            runtime_api=runtime_api,
        )


async def _events_in_order(instance):
    """Every audit event in the table, oldest first."""
    return sorted(await _stored_events(instance), key=lambda event: event.id)


async def _actions_in_order(instance):
    return [event.action for event in await _events_in_order(instance)]


def _add_provider(instance, **details):
    """Add the SSO provider ``Okta`` and return the URL of its routes."""
    response = instance.client.post(
        PROVIDERS_URL,
        json={'title': 'Okta', 'is_idp': True, 'details': {**OKTA, **details}},
    )
    assert response.status_code == 201, response.text
    return f'{PROVIDERS_URL}/{response.json()["id"]}'


def _fail_first_read(monkeypatch, store, name):
    """Make the store read ``name`` fail once, as a lost database connection would."""
    read = getattr(store, name)
    failures = [RuntimeError('database unavailable')]

    async def read_once_failing(*args, **kwargs):
        if failures:
            raise failures.pop()
        return await read(*args, **kwargs)

    monkeypatch.setattr(store, name, read_once_failing)


@pytest.mark.asyncio
async def test_disabling_a_user_records_who_did_it_and_from_where(instance):
    # Act
    response = instance.client.patch(
        f'/api/admin/directory/users/{instance.member.id}', json={'status': 'inactive'}
    )

    # Assert: the event is instance-wide, with the Super Admin as its actor.
    assert response.status_code == 200, response.text
    (event,) = await _stored_events(instance)
    assert (event.action, event.category, event.outcome) == (
        'user.disabled',
        'user',
        'success',
    )
    assert event.org_id is None
    assert (event.actor_user_id, event.actor_email) == (
        instance.root.id,
        'root@acme.org',
    )
    assert (event.target_type, event.target_id, event.target_name) == (
        'user',
        str(instance.member.id),
        'mark@acme.org',
    )
    assert (event.auth_method, event.ip, event.user_agent) == (
        'session',
        'testclient',
        'audit-test/1.0',
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('method', 'path', 'action'),
    [
        ('POST', '/api/admin/users/{user_id}/disable', 'user.disabled'),
        ('POST', '/api/admin/users/{user_id}/enable', 'user.enabled'),
        ('DELETE', '/api/admin/users/{user_id}', 'user.deleted'),
        ('DELETE', '/api/admin/directory/users/{user_id}', 'user.deleted'),
    ],
)
async def test_enabling_disabling_and_deleting_a_user_are_recorded(
    instance, method, path, action
):
    # Act
    response = instance.client.request(
        method, path.format(user_id=instance.member.id), params={'notify': False}
    )

    # Assert
    assert response.status_code < 300, response.text
    (event,) = await _stored_events(instance)
    assert (event.action, event.target_name) == (action, 'mark@acme.org')
    assert event.actor_email == 'root@acme.org'


@pytest.mark.asyncio
async def test_granting_super_admin_records_the_new_super_admin(instance):
    # Act
    response = instance.client.post(
        '/api/admin/super-admins', json={'email': 'mark@acme.org'}
    )

    # Assert
    assert response.status_code == 201, response.text
    (event,) = await _stored_events(instance)
    assert (event.action, event.org_id) == ('instance.super_admin.granted', None)
    assert (event.target_type, event.target_id, event.target_name) == (
        'user',
        str(instance.member.id),
        'mark@acme.org',
    )


@pytest.mark.asyncio
async def test_granting_super_admin_to_a_super_admin_records_nothing(instance):
    # Arrange
    body = {'user_id': str(instance.member.id)}
    instance.client.post('/api/admin/super-admins', json=body)

    # Act
    response = instance.client.post('/api/admin/super-admins', json=body)

    # Assert
    assert response.status_code == 201
    assert await _actions_in_order(instance) == ['instance.super_admin.granted']


@pytest.mark.asyncio
async def test_revoking_super_admin_is_recorded(instance):
    # Arrange
    instance.client.post(
        '/api/admin/super-admins', json={'user_id': str(instance.member.id)}
    )

    # Act
    response = instance.client.delete(f'/api/admin/super-admins/{instance.member.id}')

    # Assert
    assert response.status_code == 200, response.text
    event = (await _events_in_order(instance))[-1]
    assert (event.action, event.target_name) == (
        'instance.super_admin.revoked',
        'mark@acme.org',
    )


@pytest.mark.asyncio
async def test_suspending_an_org_is_recorded_in_that_org(instance):
    # Act
    response = instance.client.patch(
        f'/api/admin/organizations/{instance.org.id}', json={'status': 'suspended'}
    )

    # Assert: stored under the org, so its Admins see what the Super Admin did.
    assert response.status_code == 200, response.text
    (event,) = await _stored_org_events(instance, instance.org.id)
    assert (event.action, event.target_name) == ('org.status_changed', 'Acme')
    assert event.actor_email == 'root@acme.org'
    assert event.changes == [{'field': 'status', 'old': 'active', 'new': 'suspended'}]


@pytest.mark.asyncio
async def test_setting_the_status_an_org_already_has_records_nothing(instance):
    # Act
    response = instance.client.patch(
        f'/api/admin/organizations/{instance.org.id}', json={'status': 'active'}
    )

    # Assert
    assert response.status_code == 200
    assert await _stored_events(instance) == []


@pytest.mark.asyncio
async def test_a_status_change_whose_old_status_cannot_be_read_names_the_field(
    instance, monkeypatch
):
    # Arrange: the org cannot be read before the change.
    _fail_first_read(monkeypatch, OrgStore, 'get_org_by_id')

    # Act
    response = instance.client.patch(
        f'/api/admin/organizations/{instance.org.id}', json={'status': 'suspended'}
    )

    # Assert: no old value, since an empty one would be wrong.
    assert response.status_code == 200, response.text
    (event,) = await _stored_org_events(instance, instance.org.id)
    assert event.action == 'org.status_changed'
    assert event.changes == [{'field': 'status'}]


@pytest.mark.asyncio
async def test_an_org_deleted_by_a_super_admin_keeps_its_name_in_the_event(
    instance, monkeypatch
):
    # Arrange: afterwards the org's name can no longer be read.
    async def delete_org(user_id, org_id, allow_super_admin):
        async with instance.session_maker() as session:
            await session.execute(
                text('DELETE FROM org_member WHERE org_id = :id'), {'id': org_id}
            )
            await session.execute(
                text('DELETE FROM org WHERE id = :id'), {'id': org_id}
            )
            await session.commit()
        return instance.org

    monkeypatch.setattr(
        'server.routes.instance_admin.OrgService.delete_org_with_cleanup', delete_org
    )

    # Act
    response = instance.client.delete(f'/api/admin/organizations/{instance.org.id}')

    # Assert
    assert response.status_code == 200, response.text
    (event,) = await _stored_org_events(instance, instance.org.id)
    assert event.action == 'org.deleted'
    assert (event.org_name, event.target_name) == ('Acme', 'Acme')
    assert event.actor_email == 'root@acme.org'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('body', 'action', 'change'),
    [
        (
            {'action': 'set_role', 'role': 'admin'},
            'org.member.role_changed',
            {'field': 'role', 'old': 'member', 'new': 'admin'},
        ),
        (
            {'action': 'suspend'},
            'org.member.status_changed',
            {'field': 'status', 'old': 'active', 'new': 'inactive'},
        ),
        (
            {'action': 'remove'},
            'org.member.removed',
            {'field': 'role', 'old': 'member', 'new': None},
        ),
    ],
)
async def test_a_membership_changed_by_a_super_admin_is_recorded_in_its_org(
    instance, body, action, change
):
    # Act
    response = instance.client.post(
        f'/api/admin/directory/users/{instance.member.id}/groups',
        json={**body, 'org_ids': [str(instance.org.id)]},
    )

    # Assert
    assert response.status_code == 200, response.text
    (event,) = await _stored_org_events(instance, instance.org.id)
    assert (event.action, event.category) == (action, 'member')
    assert (event.target_id, event.target_name) == (
        str(instance.member.id),
        'mark@acme.org',
    )
    assert event.changes == [change]


@pytest.mark.asyncio
async def test_a_user_added_to_an_org_by_a_super_admin_is_recorded_there(instance):
    # Arrange
    other = instance.create_org(name='Beta')

    # Act
    response = instance.client.post(
        f'/api/admin/directory/users/{instance.member.id}/groups',
        json={'action': 'add', 'role': 'admin', 'org_ids': [str(other.id)]},
    )

    # Assert
    assert response.status_code == 200, response.text
    (event,) = await _stored_events(instance)
    assert (event.action, event.org_id, event.org_name) == (
        'org.member.added',
        other.id,
        'Beta',
    )
    assert event.changes == [{'field': 'role', 'old': None, 'new': 'admin'}]


@pytest.mark.asyncio
async def test_adding_an_sso_provider_records_its_settings_and_names_its_secret(
    instance,
):
    # Act
    _add_provider(instance)

    # Assert
    (event,) = await _stored_events(instance)
    assert (event.action, event.category, event.target_name) == (
        'instance.auth_provider.created',
        'auth_provider',
        'Okta',
    )
    changes = {change['field']: change for change in event.changes}
    assert changes['details.client_id'] == {
        'field': 'details.client_id',
        'old': None,
        'new': 'okta-client',
    }
    assert changes['details.client_secret'] == {'field': 'details.client_secret'}


@pytest.mark.asyncio
async def test_editing_an_sso_provider_records_the_old_and_new_values(instance):
    # Arrange
    provider = _add_provider(instance)

    # Act
    response = instance.client.patch(
        provider,
        json={
            'title': 'Okta SSO',
            'details': {
                **OKTA,
                'client_secret': 'canary-rotated-secret',
                'token_url': 'https://acme.okta.com/oauth2/token',
            },
        },
    )

    # Assert: a new secret is listed by name, without its value.
    assert response.status_code == 200, response.text
    event = (await _events_in_order(instance))[-1]
    assert (event.action, event.target_name) == (
        'instance.auth_provider.updated',
        'Okta SSO',
    )
    assert event.changes == [
        {
            'field': 'details.token_url',
            'old': 'https://acme.okta.com/token',
            'new': 'https://acme.okta.com/oauth2/token',
        },
        {'field': 'title', 'old': 'Okta', 'new': 'Okta SSO'},
        {'field': 'details.client_secret'},
    ]


@pytest.mark.asyncio
async def test_saving_an_sso_provider_unchanged_records_nothing(instance):
    # Arrange
    provider = _add_provider(instance)

    # Act
    response = instance.client.patch(provider, json={'title': 'Okta', 'details': OKTA})

    # Assert
    assert response.status_code == 200, response.text
    assert await _actions_in_order(instance) == ['instance.auth_provider.created']


@pytest.mark.asyncio
async def test_removing_an_sso_provider_is_recorded(instance):
    # Arrange
    provider = _add_provider(instance)

    # Act
    response = instance.client.delete(provider)

    # Assert
    assert response.status_code == 204, response.text
    event = (await _events_in_order(instance))[-1]
    assert (event.action, event.target_name) == (
        'instance.auth_provider.deleted',
        'Okta',
    )


@pytest.mark.asyncio
async def test_moving_a_user_link_records_the_old_and_new_user(instance):
    # Arrange: Mark's Okta identity is linked to his account.
    provider = _add_provider(instance)
    link = await AuthProviderUserStore().link(
        oauth_provider_id=int(provider.rsplit('/', 1)[1]),
        user_id=instance.member.id,
        external_subject_id='00u1',
        external_email='mark@okta.example',
    )
    other = instance.create_user(email='mary@acme.org')

    # Act
    response = instance.client.patch(
        f'{provider}/users/{link.id}', json={'user_id': str(other.id)}
    )

    # Assert
    assert response.status_code == 200, response.text
    event = (await _events_in_order(instance))[-1]
    assert (event.action, event.target_name) == (
        'instance.auth_provider.user_link.updated',
        'mark@okta.example',
    )
    assert event.changes == [
        {'field': 'user_id', 'old': str(instance.member.id), 'new': str(other.id)}
    ]


@pytest.mark.asyncio
async def test_turning_on_a_feature_flag_records_the_old_and_new_value(instance):
    # Arrange
    instance.client.post(FLAGS_URL, json={'key': 'ENABLE_FACTORIES'})

    # Act
    response = instance.client.patch(
        f'{FLAGS_URL}/ENABLE_FACTORIES', json={'enabled': True}
    )

    # Assert
    assert response.status_code == 200, response.text
    created, updated = await _events_in_order(instance)
    assert (created.action, created.target_name) == (
        'instance.feature_flag.created',
        'ENABLE_FACTORIES',
    )
    assert (updated.action, updated.category, updated.org_id) == (
        'instance.feature_flag.updated',
        'feature_flag',
        None,
    )
    assert updated.changes == [{'field': 'enabled', 'old': False, 'new': True}]


@pytest.mark.asyncio
async def test_saving_a_feature_flag_unchanged_records_nothing(instance):
    # Arrange
    instance.client.post(FLAGS_URL, json={'key': 'ENABLE_FACTORIES', 'enabled': True})

    # Act
    response = instance.client.patch(
        f'{FLAGS_URL}/ENABLE_FACTORIES', json={'enabled': True}
    )

    # Assert
    assert response.status_code == 200
    assert await _actions_in_order(instance) == ['instance.feature_flag.created']


@pytest.mark.asyncio
async def test_a_flag_change_whose_old_value_cannot_be_read_names_the_field(
    instance, monkeypatch
):
    # Arrange: the flag cannot be read before the change.
    instance.client.post(FLAGS_URL, json={'key': 'ENABLE_FACTORIES'})
    _fail_first_read(monkeypatch, FeatureFlagStore, 'get_flag')

    # Act
    response = instance.client.patch(
        f'{FLAGS_URL}/ENABLE_FACTORIES', json={'enabled': True}
    )

    # Assert: no old value, since an empty one would be wrong.
    assert response.status_code == 200, response.text
    updated = (await _events_in_order(instance))[-1]
    assert updated.action == 'instance.feature_flag.updated'
    assert updated.changes == [{'field': 'enabled'}]


@pytest.mark.asyncio
async def test_adding_and_removing_a_feature_flag_rule_are_recorded(instance):
    # Arrange
    instance.client.post(FLAGS_URL, json={'key': 'ENABLE_FACTORIES'})
    rule = {'effect': 'include', 'org_id': str(instance.org.id)}

    # Act
    added = instance.client.post(f'{FLAGS_URL}/ENABLE_FACTORIES/rules', json=rule)
    rule_id = added.json()['rules'][0]['id']
    removed = instance.client.delete(f'{FLAGS_URL}/ENABLE_FACTORIES/rules/{rule_id}')

    # Assert: the rule's organization is shown when it is added and removed.
    assert (added.status_code, removed.status_code) == (201, 200)
    _, added_event, removed_event = await _events_in_order(instance)
    assert (added_event.action, removed_event.action) == (
        'instance.feature_flag.rule.added',
        'instance.feature_flag.rule.removed',
    )
    org_id = {'field': 'org_id', 'old': None, 'new': str(instance.org.id)}
    assert org_id in added_event.changes
    assert {**org_id, 'old': org_id['new'], 'new': None} in removed_event.changes


@pytest.mark.asyncio
async def test_a_rule_of_another_flag_is_not_removed_through_this_flag(instance):
    # Arrange
    for key in ('ENABLE_FACTORIES', 'ENABLE_REPORTS'):
        instance.client.post(FLAGS_URL, json={'key': key})
    added = instance.client.post(
        f'{FLAGS_URL}/ENABLE_REPORTS/rules', json={'effect': 'include'}
    )
    rule_id = added.json()['rules'][0]['id']

    # Act
    removed = instance.client.delete(f'{FLAGS_URL}/ENABLE_FACTORIES/rules/{rule_id}')

    # Assert: the rule stays on its flag, and no removal is recorded.
    assert removed.status_code == 404
    assert instance.client.get(f'{FLAGS_URL}/ENABLE_REPORTS').json()['rules']
    assert 'instance.feature_flag.rule.removed' not in await _actions_in_order(instance)


@pytest.mark.asyncio
async def test_deleting_a_feature_flag_is_recorded(instance):
    # Arrange
    instance.client.post(FLAGS_URL, json={'key': 'ENABLE_FACTORIES'})

    # Act
    response = instance.client.delete(f'{FLAGS_URL}/ENABLE_FACTORIES')

    # Assert
    assert response.status_code == 204, response.text
    event = (await _events_in_order(instance))[-1]
    assert (event.action, event.target_name) == (
        'instance.feature_flag.deleted',
        'ENABLE_FACTORIES',
    )


@pytest.mark.asyncio
async def test_changing_the_company_name_and_logo_names_the_logo_only(instance):
    # Act
    response = instance.client.patch(
        '/api/admin/instance-settings', json={'company_name': 'Acme', 'logo': LOGO}
    )

    # Assert
    assert response.status_code == 200, response.text
    (event,) = await _stored_events(instance)
    assert (event.action, event.target_name) == (
        'instance.settings.updated',
        'Instance settings',
    )
    assert event.changes == [
        {'field': 'company_name', 'old': None, 'new': 'Acme'},
        {'field': 'logo'},
    ]


@pytest.mark.asyncio
async def test_changing_an_operational_setting_records_the_old_and_new_value(
    instance,
):
    # Arrange
    url = '/api/admin/operational-settings'
    instance.client.patch(url, json={'concurrent_sandboxes': 5})

    # Act
    response = instance.client.patch(url, json={'concurrent_sandboxes': 8})

    # Assert
    assert response.status_code == 200, response.text
    event = (await _events_in_order(instance))[-1]
    assert (event.action, event.target_name) == (
        'instance.settings.updated',
        'Operational settings',
    )
    assert event.changes == [{'field': 'concurrent_sandboxes', 'old': 5, 'new': 8}]


@pytest.mark.asyncio
async def test_changing_the_resolver_label_records_the_old_and_new_label(instance):
    # Act
    response = instance.client.put(
        '/api/admin/resolver-label', json={'resolver_label': 'oh-agent'}
    )

    # Assert
    assert response.status_code == 200, response.text
    (event,) = await _stored_events(instance)
    assert (event.action, event.target_name) == (
        'instance.settings.updated',
        'Resolver label',
    )
    assert event.changes == [
        {'field': 'resolver_label', 'old': 'openhands', 'new': 'oh-agent'}
    ]


@pytest.mark.asyncio
async def test_saving_instance_settings_unchanged_records_nothing(instance):
    # Arrange
    instance.client.patch('/api/admin/instance-settings', json={'company_name': 'Acme'})

    # Act
    response = instance.client.patch(
        '/api/admin/instance-settings', json={'company_name': 'Acme'}
    )

    # Assert
    assert response.status_code == 200
    assert await _actions_in_order(instance) == ['instance.settings.updated']


@pytest.mark.asyncio
async def test_provider_secrets_and_the_logo_are_never_recorded(instance, audit_stream):
    # Act
    provider = _add_provider(instance)
    instance.client.patch(
        provider, json={'details': {**OKTA, 'client_secret': f'{CLIENT_SECRET}-2'}}
    )
    instance.client.patch('/api/admin/instance-settings', json={'logo': LOGO})

    # Assert: the table and the log stream each hold the three events, and
    # neither holds a client secret or the logo.
    async with instance.session_maker() as session:
        rows = await session.scalars(
            text('SELECT row_to_json(event)::text FROM audit_event event')
        )
        stored = ''.join(rows)
    logged = json.dumps([vars(line) for line in audit_stream.records], default=str)
    for recorded in (stored, logged):
        for action in (
            'instance.auth_provider.created',
            'instance.auth_provider.updated',
            'instance.settings.updated',
        ):
            assert action in recorded
        for value in (CLIENT_SECRET, LOGO):
            assert value not in recorded


# Instance admin: sandbox access, quotas, the GitLab relay, sandbox specs and
# the model catalog.

QUOTA_URL = '/api/admin/quota'
RELAY_URL = '/api/admin/gitlab-relay/organizations'
SPECS_URL = '/api/admin/warm-runtimes'
MODELS_URL = '/api/admin/models'
ENV_VALUE = 'canary-env-value'
SPEC = {
    'image': 'ghcr.io/openhands/agent-server:1',
    'working_dir': '/workspace',
    'environment': {'API_TOKEN': ENV_VALUE},
    'resources': {'limits': {'cpu': '2'}},
    'idle_seconds': 600,
}
MODEL = {'model_name': 'claude-sonnet', 'provider': 'anthropic'}
MODEL_URL = f'{MODELS_URL}/anthropic/claude-sonnet'
# A model of the ``openhands`` provider is propagated to LiteLLM when it is free.
OPENHANDS_MODEL = {'model_name': 'claude-sonnet', 'provider': 'openhands'}
OPENHANDS_MODEL_URL = f'{MODELS_URL}/openhands/claude-sonnet'


def _create_spec(instance, **settings):
    """Create the sandbox spec ``large``."""
    response = instance.client.post(
        SPECS_URL, json={'name': 'large', **SPEC, **settings}
    )
    assert response.status_code == 201, response.text


async def _request_quota(instance):
    """Mark asks for 40 sandboxes a day. Returns the URL that approves it."""
    now = datetime.now(UTC)
    async with instance.session_maker() as session:
        request = QuotaIncreaseRequest(
            user_id=instance.member.id,
            work_email='mark@acme.org',
            baseline_limit=10,
            requested_limit=40,
            status=QuotaIncreaseRequest.STATUS_PENDING,
            created_at=now,
            updated_at=now,
        )
        session.add(request)
        await session.commit()
        return f'{QUOTA_URL}/requests/{request.id}/approve'


@pytest.mark.asyncio
async def test_resetting_an_orgs_sandbox_access_is_recorded_in_that_org(instance):
    # Arrange: the org's Admins allow one sandbox spec.
    org = instance.create_org(
        name='Beta',
        allowed_sandbox_spec_names=['standard'],
        default_sandbox_spec_name='standard',
    )

    # Act
    response = instance.client.delete(
        f'/api/admin/organizations/{org.id}/sandbox-access'
    )

    # Assert
    assert response.status_code == 204, response.text
    (event,) = await _stored_org_events(instance, org.id)
    assert (event.action, event.target_name) == ('org.updated', 'Beta')
    assert event.actor_email == 'root@acme.org'
    assert event.changes == [
        {'field': 'allowed_sandbox_spec_names', 'old': ['standard'], 'new': None},
        {'field': 'default_sandbox_spec_name', 'old': 'standard', 'new': None},
    ]


@pytest.mark.asyncio
async def test_resetting_sandbox_access_an_org_never_saved_records_nothing(instance):
    # Act
    response = instance.client.delete(
        f'/api/admin/organizations/{instance.org.id}/sandbox-access'
    )

    # Assert
    assert response.status_code == 204, response.text
    assert await _stored_events(instance) == []


@pytest.mark.asyncio
async def test_setting_an_org_quota_is_recorded_in_that_org(instance):
    # Act
    response = instance.client.put(
        f'{QUOTA_URL}/orgs/{instance.org.id}/quota', json={'daily_sandbox_limit': 25}
    )

    # Assert
    assert response.status_code == 200, response.text
    (event,) = await _stored_org_events(instance, instance.org.id)
    assert (event.action, event.category, event.target_name) == (
        'org.updated',
        'organization',
        'Acme',
    )
    assert event.actor_email == 'root@acme.org'
    assert event.changes == [{'field': 'daily_sandbox_limit', 'old': None, 'new': 25}]


@pytest.mark.asyncio
async def test_setting_a_user_quota_is_recorded_as_an_instance_wide_event(instance):
    # Act
    response = instance.client.put(
        f'{QUOTA_URL}/users/{instance.member.id}/quota',
        json={'daily_sandbox_limit': 50},
    )

    # Assert
    assert response.status_code == 200, response.text
    (event,) = await _stored_events(instance)
    assert (event.action, event.category, event.org_id) == (
        'user.updated',
        'user',
        None,
    )
    assert (event.target_type, event.target_id, event.target_name) == (
        'user',
        str(instance.member.id),
        'mark@acme.org',
    )
    assert event.changes == [{'field': 'daily_sandbox_limit', 'old': None, 'new': 50}]


@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['orgs/{org_id}/quota', 'users/{user_id}/quota'])
async def test_saving_the_quota_it_already_has_records_nothing(instance, path):
    # Arrange
    url = f'{QUOTA_URL}/' + path.format(
        org_id=instance.org.id, user_id=instance.member.id
    )
    instance.client.put(url, json={'daily_sandbox_limit': 25})

    # Act
    response = instance.client.put(url, json={'daily_sandbox_limit': 25})

    # Assert
    assert response.status_code == 200, response.text
    assert len(await _stored_events(instance)) == 1


@pytest.mark.asyncio
async def test_approving_a_quota_request_records_the_users_new_limit(instance):
    # Arrange
    approve_url = await _request_quota(instance)

    # Act
    response = instance.client.post(approve_url)

    # Assert
    assert response.status_code == 200, response.text
    (event,) = await _stored_events(instance)
    assert (event.action, event.target_name) == ('user.updated', 'mark@acme.org')
    assert event.actor_email == 'root@acme.org'
    assert event.changes == [{'field': 'daily_sandbox_limit', 'old': None, 'new': 40}]


@pytest.mark.asyncio
async def test_approving_a_quota_request_again_records_nothing(instance):
    # Arrange
    approve_url = await _request_quota(instance)
    instance.client.post(approve_url)

    # Act
    response = instance.client.post(approve_url)

    # Assert
    assert response.status_code == 200, response.text
    assert await _actions_in_order(instance) == ['user.updated']


@pytest.mark.asyncio
async def test_adding_an_org_to_the_gitlab_relay_is_recorded_in_that_org(instance):
    # Act
    response = instance.client.put(f'{RELAY_URL}/{instance.org.id}')

    # Assert: the event of a rule added to the flag, stored under the org.
    assert response.status_code == 200, response.text
    (event,) = await _stored_org_events(instance, instance.org.id)
    assert (event.action, event.category, event.target_name) == (
        'instance.feature_flag.rule.added',
        'feature_flag',
        'ENABLE_GITLAB_RELAY',
    )
    assert event.actor_email == 'root@acme.org'
    assert event.changes == [
        {'field': 'effect', 'old': None, 'new': 'include'},
        {'field': 'org_id', 'old': None, 'new': str(instance.org.id)},
    ]


@pytest.mark.asyncio
async def test_adding_an_org_already_on_the_gitlab_relay_records_nothing(instance):
    # Arrange
    instance.client.put(f'{RELAY_URL}/{instance.org.id}')

    # Act
    response = instance.client.put(f'{RELAY_URL}/{instance.org.id}')

    # Assert
    assert response.status_code == 200, response.text
    assert await _actions_in_order(instance) == ['instance.feature_flag.rule.added']


@pytest.mark.asyncio
async def test_removing_an_org_from_the_gitlab_relay_is_recorded_in_that_org(instance):
    # Arrange
    instance.client.put(f'{RELAY_URL}/{instance.org.id}')

    # Act
    response = instance.client.delete(f'{RELAY_URL}/{instance.org.id}')

    # Assert
    assert response.status_code == 200, response.text
    event = (await _stored_org_events(instance, instance.org.id))[-1]
    assert (event.action, event.target_name) == (
        'instance.feature_flag.rule.removed',
        'ENABLE_GITLAB_RELAY',
    )
    assert event.changes == [
        {'field': 'effect', 'old': 'include', 'new': None},
        {'field': 'org_id', 'old': str(instance.org.id), 'new': None},
    ]


@pytest.mark.asyncio
async def test_removing_an_org_that_is_not_on_the_gitlab_relay_records_nothing(
    instance,
):
    # Act
    response = instance.client.delete(f'{RELAY_URL}/{instance.org.id}')

    # Assert
    assert response.status_code == 200, response.text
    assert await _stored_events(instance) == []


@pytest.mark.asyncio
async def test_creating_a_sandbox_spec_records_its_settings_and_names_its_environment(
    instance,
):
    # Act
    _create_spec(instance)

    # Assert
    (event,) = await _stored_events(instance)
    assert (event.action, event.category, event.org_id) == (
        'instance.sandbox_spec.created',
        'sandbox_spec',
        None,
    )
    assert (event.target_type, event.target_id, event.target_name) == (
        'sandbox_spec',
        'large',
        'large',
    )
    assert event.actor_email == 'root@acme.org'
    assert event.changes == [
        {'field': 'environment'},
        {'field': 'idle_seconds', 'old': None, 'new': 600},
        {'field': 'image', 'old': None, 'new': 'ghcr.io/openhands/agent-server:1'},
        {'field': 'resources.limits.cpu', 'old': None, 'new': '2'},
        {'field': 'working_dir', 'old': None, 'new': '/workspace'},
    ]


@pytest.mark.asyncio
async def test_editing_a_sandbox_spec_records_the_old_and_new_values(instance):
    # Arrange
    _create_spec(instance)

    # Act
    response = instance.client.put(
        f'{SPECS_URL}/large',
        json={
            **SPEC,
            'image': 'ghcr.io/openhands/agent-server:2',
            'environment': {'API_TOKEN': f'{ENV_VALUE}-2'},
        },
    )

    # Assert: the environment is listed by name, without its values.
    assert response.status_code == 200, response.text
    event = (await _events_in_order(instance))[-1]
    assert (event.action, event.target_name) == (
        'instance.sandbox_spec.updated',
        'large',
    )
    assert event.changes == [
        {'field': 'environment'},
        {
            'field': 'image',
            'old': 'ghcr.io/openhands/agent-server:1',
            'new': 'ghcr.io/openhands/agent-server:2',
        },
    ]


@pytest.mark.asyncio
async def test_saving_a_sandbox_spec_unchanged_records_nothing(instance):
    # Arrange
    _create_spec(instance)

    # Act
    response = instance.client.put(f'{SPECS_URL}/large', json=SPEC)

    # Assert
    assert response.status_code == 200, response.text
    assert await _actions_in_order(instance) == ['instance.sandbox_spec.created']


@pytest.mark.asyncio
async def test_a_sandbox_spec_saved_without_its_egress_group_is_still_recorded(
    instance,
):
    # Arrange: runtime-api saves the spec, but not its egress group.
    instance.runtime_api.state.egress_groups = ['restricted']
    instance.runtime_api.state.drop_egress_group = True

    # Act
    response = instance.client.post(
        SPECS_URL,
        json={'name': 'large', **SPEC, 'count': 0, 'egress_group': 'restricted'},
    )

    # Assert: the save is refused, and the spec that was saved is recorded.
    assert response.status_code == 502, response.text
    assert await _actions_in_order(instance) == ['instance.sandbox_spec.created']


@pytest.mark.asyncio
async def test_deleting_a_sandbox_spec_is_recorded(instance):
    # Arrange
    _create_spec(instance)

    # Act
    response = instance.client.delete(f'{SPECS_URL}/large')

    # Assert
    assert response.status_code == 204, response.text
    event = (await _events_in_order(instance))[-1]
    assert (event.action, event.target_name) == (
        'instance.sandbox_spec.deleted',
        'large',
    )


@pytest.mark.asyncio
async def test_making_a_sandbox_spec_private_records_who_may_use_it(instance):
    # Arrange
    _create_spec(instance)

    # Act
    response = instance.client.put(
        f'{SPECS_URL}/large/access',
        json={'is_private': True, 'org_ids': [str(instance.org.id)]},
    )

    # Assert
    assert response.status_code == 200, response.text
    event = (await _events_in_order(instance))[-1]
    assert (event.action, event.target_name, event.org_id) == (
        'instance.sandbox_spec.access.updated',
        'large',
        None,
    )
    assert event.changes == [
        {'field': 'is_private', 'old': False, 'new': True},
        {'field': 'org_ids', 'old': [], 'new': [str(instance.org.id)]},
    ]


@pytest.mark.asyncio
async def test_saving_the_access_a_sandbox_spec_already_has_records_nothing(instance):
    # Arrange
    _create_spec(instance)
    access = {'is_private': True, 'org_ids': [str(instance.org.id)]}
    instance.client.put(f'{SPECS_URL}/large/access', json=access)

    # Act
    response = instance.client.put(f'{SPECS_URL}/large/access', json=access)

    # Assert
    assert response.status_code == 200, response.text
    assert await _actions_in_order(instance) == [
        'instance.sandbox_spec.created',
        'instance.sandbox_spec.access.updated',
    ]


@pytest.mark.asyncio
async def test_what_a_sandbox_spec_runs_with_is_never_recorded(instance, audit_stream):
    # Act: a token is set in the environment, the command and the arguments,
    # then replaced in each.
    _create_spec(instance, command=['agent', f'--token={ENV_VALUE}'], args=[ENV_VALUE])
    instance.client.put(
        f'{SPECS_URL}/large',
        json={
            **SPEC,
            'environment': {'API_TOKEN': f'{ENV_VALUE}-2'},
            'command': ['agent', f'--token={ENV_VALUE}-2'],
            'args': [f'{ENV_VALUE}-2'],
        },
    )

    # Assert: the table and the log stream each hold both events, and neither
    # holds the token.
    async with instance.session_maker() as session:
        rows = await session.scalars(
            text('SELECT row_to_json(event)::text FROM audit_event event')
        )
        stored = ''.join(rows)
    logged = json.dumps([vars(line) for line in audit_stream.records], default=str)
    for recorded in (stored, logged):
        for action in (
            'instance.sandbox_spec.created',
            'instance.sandbox_spec.updated',
        ):
            assert action in recorded
        assert ENV_VALUE not in recorded


@pytest.mark.asyncio
async def test_adding_a_model_records_its_switches_and_who_added_it(instance):
    # Act
    response = instance.client.post(MODELS_URL, json={**MODEL, 'is_free': True})

    # Assert: the event is instance-wide, with the caller as its actor.
    assert response.status_code == 201, response.text
    (event,) = await _stored_events(instance)
    assert (event.action, event.category, event.org_id) == (
        'instance.model.created',
        'model',
        None,
    )
    assert (event.target_type, event.target_id, event.target_name) == (
        'model',
        'anthropic/claude-sonnet',
        'anthropic/claude-sonnet',
    )
    assert (event.actor_user_id, event.actor_email) == (
        instance.root.id,
        'root@acme.org',
    )
    assert event.changes == [
        {'field': 'is_default', 'old': None, 'new': False},
        {'field': 'is_enabled', 'old': None, 'new': True},
        {'field': 'is_free', 'old': None, 'new': True},
        {'field': 'is_verified', 'old': None, 'new': True},
    ]


@pytest.mark.asyncio
async def test_editing_a_model_records_the_old_and_new_values(instance):
    # Arrange
    instance.client.post(MODELS_URL, json=MODEL)

    # Act
    response = instance.client.put(MODEL_URL, json={'is_enabled': False})

    # Assert
    assert response.status_code == 200, response.text
    event = (await _events_in_order(instance))[-1]
    assert (event.action, event.target_name) == (
        'instance.model.updated',
        'anthropic/claude-sonnet',
    )
    assert event.changes == [{'field': 'is_enabled', 'old': True, 'new': False}]


@pytest.mark.asyncio
async def test_saving_a_model_unchanged_records_nothing(instance):
    # Arrange
    instance.client.post(MODELS_URL, json=MODEL)

    # Act
    response = instance.client.put(MODEL_URL, json={'is_enabled': True})

    # Assert
    assert response.status_code == 200, response.text
    assert await _actions_in_order(instance) == ['instance.model.created']


@pytest.mark.asyncio
async def test_removing_a_model_is_recorded(instance):
    # Arrange
    instance.client.post(MODELS_URL, json=MODEL)

    # Act
    response = instance.client.delete(MODEL_URL)

    # Assert
    assert response.status_code == 200, response.text
    event = (await _events_in_order(instance))[-1]
    assert (event.action, event.target_name) == (
        'instance.model.deleted',
        'anthropic/claude-sonnet',
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('existing', 'method', 'url', 'body', 'action'),
    [
        (
            None,
            'POST',
            MODELS_URL,
            {**OPENHANDS_MODEL, 'is_free': True},
            'instance.model.created',
        ),
        (
            {'is_free': False},
            'PUT',
            OPENHANDS_MODEL_URL,
            {'is_free': True},
            'instance.model.updated',
        ),
        (
            {'is_free': True},
            'DELETE',
            OPENHANDS_MODEL_URL,
            None,
            'instance.model.deleted',
        ),
    ],
)
async def test_a_model_change_that_does_not_reach_litellm_is_still_recorded(
    instance, monkeypatch, existing, method, url, body, action
):
    # Arrange: the catalog saves the change, then LiteLLM cannot be reached.
    sync = AsyncMock()
    monkeypatch.setattr(
        'storage.lite_llm_manager.LiteLlmManager.sync_free_model_allowlists', sync
    )
    if existing:
        instance.client.post(MODELS_URL, json={**OPENHANDS_MODEL, **existing})
    sync.side_effect = RuntimeError('LiteLLM unavailable')

    # Act
    response = instance.client.request(method, url, json=body)

    # Assert: the request fails, and the change that was saved is recorded.
    assert response.status_code == 502, response.text
    assert (await _actions_in_order(instance))[-1] == action


# Integrations: Jira workspaces and Git provider webhooks.

JIRA_SITE = 'acme.atlassian.net'
JIRA_DC_HOST = 'jira.acme.org'
# Each Jira product: its routes, its workspace and the target type of its events.
JIRA_PRODUCTS = {
    'jira': ('/integration/jira', JIRA_SITE, 'jira_workspace'),
    'jira-dc': ('/integration/jira-dc', JIRA_DC_HOST, 'jira_dc_workspace'),
}
WEBHOOK_SECRET = 'canary-webhook-secret'
SERVICE_TOKEN = 'canary-service-token'
ADMIN_TOKEN = 'canary-admin-token'
OAUTH_TOKEN = 'canary-oauth-token'
BITBUCKET_REPO = {'resource': {'project_key': 'PROJ', 'repo_slug': 'api'}}
BITBUCKET_WEBHOOK = 'bitbucket_data_center/PROJ/api'
INTEGRATION_STORES = (
    'jira_integration_store',
    'jira_dc_integration_store',
    'gitlab_webhook_store',
    'bitbucket_dc_webhook_store',
    'azure_devops_webhook_store',
)


class _JiraSignIn:
    """Jira's side of the OAuth sign-in: the token, the sites and the user."""

    def __init__(self, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return None

    async def post(self, url, **kwargs):
        return self._answer({'access_token': OAUTH_TOKEN})

    async def get(self, url, **kwargs):
        if 'accessible-resources' in url:
            return self._answer([{'id': 'cloud-1', 'url': f'https://{JIRA_SITE}'}])
        return self._answer({'account_id': 'jira-user', 'key': 'jira-user'})

    @staticmethod
    def _answer(payload):
        return SimpleNamespace(status_code=200, json=lambda: payload, text='')


class _OAuthStates(dict):
    """The Redis keys under which a save waits for the sign-in at Jira."""

    def setex(self, key, ttl, value):
        self[key] = value
        return True


@pytest.fixture
async def integrations(team, monkeypatch, async_session_maker, oauth_v2_login_off):
    """The team's org with the integration routes, the Owner signed in.

    The routes run on the test database. Only what leaves the server is
    replaced: Jira, the Git providers, Redis and the key that encrypts the
    stored credentials. Jira workspaces are saved without OAuth unless a test
    calls ``use_oauth``.
    """
    for module in INTEGRATION_STORES:
        monkeypatch.setattr(f'storage.{module}.a_session_maker', async_session_maker)

    # A browser that returns from the sign-in at Jira does not send its cookie.
    session_cookie = SimpleNamespace(sent=True)
    user_auth = MagicMock(spec=SaasUserAuth)
    user_auth.get_auth_type.return_value = AuthType.COOKIE
    user_auth.get_user_id = AsyncMock(side_effect=lambda: str(team.session.user.id))
    user_auth.get_user_email = AsyncMock(side_effect=lambda: team.session.user.email)
    user_auth.is_service_account.return_value = False
    user_auth.get_effective_org_id = AsyncMock(return_value=team.org.id)
    user_auth.get_target_org_id_for_permission_check = AsyncMock(
        return_value=team.org.id
    )

    async def get_user_auth(request):
        if not session_cookie.sent:
            raise NoCredentialsError('failed to authenticate')
        return user_auth

    for module in (
        'server.services.audit_service',
        'server.auth.org_context',
        'server.routes.integration.jira',
        'server.routes.integration.jira_dc',
    ):
        monkeypatch.setattr(f'{module}.get_user_auth', get_user_auth)

    encryption = SimpleNamespace(
        encrypt_text=lambda value: f'encrypted:{value}',
        decrypt_text=lambda value: value.removeprefix('encrypted:'),
    )
    oauth_states = _OAuthStates()
    jira_sign_in = SimpleNamespace(
        AsyncClient=_JiraSignIn, RequestError=httpx.RequestError
    )
    for module in (jira, jira_dc):
        monkeypatch.setattr(module, 'token_manager', encryption)
        monkeypatch.setattr(module, 'redis_client', oauth_states)
        monkeypatch.setattr(module, 'httpx', jira_sign_in)
    monkeypatch.setattr(jira, 'JIRA_ENABLE_OAUTH', False)
    monkeypatch.setattr(jira, '_resolve_jira_cloud_id', AsyncMock(return_value='c1'))
    monkeypatch.setattr(jira, '_validate_service_account', AsyncMock())
    monkeypatch.setattr(jira_dc, 'JIRA_DC_ENABLE_OAUTH', False)
    monkeypatch.setattr(jira_dc, 'JIRA_DC_BASE_URL', f'https://{JIRA_DC_HOST}')
    monkeypatch.setattr(jira_dc, 'get_jira_dc_managed_service_account', lambda: None)
    monkeypatch.setattr(
        jira_dc, 'get_jira_dc_service_account_config_error', lambda: None
    )
    # The webhook that a Jira admin's token installs in Jira Data Center.
    jira_dc_webhooks = jira_dc.jira_dc_manager
    monkeypatch.setattr(jira_dc_webhooks, 'register_webhook', AsyncMock())
    monkeypatch.setattr(
        jira_dc_webhooks, 'delete_webhook', AsyncMock(return_value=True)
    )

    def use_oauth():
        monkeypatch.setattr(jira, 'JIRA_ENABLE_OAUTH', True)
        monkeypatch.setattr(jira_dc, 'JIRA_DC_ENABLE_OAUTH', True)

    gitlab_api = MagicMock(spec=SaaSGitLabService)
    gitlab_api.resolve_provider_id = AsyncMock(return_value=None)
    gitlab_api.check_user_has_admin_access_to_resource = AsyncMock(
        return_value=(True, None)
    )
    monkeypatch.setattr(gitlab, 'GitLabServiceImpl', lambda **kwargs: gitlab_api)
    monkeypatch.setattr(gitlab, 'verify_webhook_conditions', AsyncMock())
    monkeypatch.setattr(
        gitlab, 'install_webhook_on_resource', AsyncMock(return_value=('7', None))
    )

    bitbucket = AsyncMock()
    bitbucket.user_has_admin_access.return_value = True
    bitbucket.check_webhook_exists_on_repository.return_value = (False, None)
    bitbucket.create_repository_webhook.return_value = '77'
    monkeypatch.setattr(
        bitbucket_dc, 'SaaSBitbucketDCService', lambda **kwargs: bitbucket
    )

    azure = AsyncMock()
    azure.get_accessible_organizations.return_value = ['Acme']
    azure.list_service_hook_subscriptions.return_value = []
    azure.create_pr_comment_service_hook.return_value = {'id': 'pr-hook'}
    azure.create_work_item_comment_service_hook.return_value = {'id': 'work-hook'}
    monkeypatch.setattr(azure_devops, 'SaaSAzureDevOpsService', lambda **kwargs: azure)
    monkeypatch.setattr(azure_devops, 'AZURE_DEVOPS_WEBHOOK_SECRET', WEBHOOK_SECRET)

    app = team.client.app
    for router in (
        jira.jira_integration_router,
        jira_dc.jira_dc_integration_router,
        gitlab.gitlab_integration_router,
        bitbucket_dc.bitbucket_dc_integration_router,
        azure_devops.azure_devops_integration_router,
    ):
        app.include_router(router)
    app.dependency_overrides[reject_service_account] = lambda: None

    team.session_cookie = session_cookie
    team.oauth_states = oauth_states
    team.use_oauth = use_oauth
    team.jira_dc_webhooks = jira_dc_webhooks
    team.azure = azure
    return team


def _save_workspace(integrations, product='jira', **changes):
    """Save a Jira workspace's settings, as the configure form sends them."""
    base, workspace, _ = JIRA_PRODUCTS[product]
    body = {
        'workspace_name': workspace,
        'webhook_secret': WEBHOOK_SECRET,
        'svc_acc_email': 'bot@acme.org',
        'svc_acc_api_key': SERVICE_TOKEN,
        'is_active': True,
    } | changes
    response = integrations.client.post(f'{base}/workspaces', json=body)
    assert response.status_code == 200, response.text


def _return_from_jira(integrations, product):
    """Finish the save that waits for the sign-in at Jira, with no session cookie."""
    integrations.session_cookie.sent = False
    try:
        return integrations.client.get(
            f'{JIRA_PRODUCTS[product][0]}/callback',
            params={'code': 'code', 'state': list(integrations.oauth_states)[-1]},
            follow_redirects=False,
        )
    finally:
        integrations.session_cookie.sent = True


@pytest.mark.asyncio
@pytest.mark.parametrize('product', ['jira', 'jira-dc'])
async def test_linking_a_jira_workspace_records_who_did_it_and_from_where(
    integrations, product
):
    # Arrange
    base, workspace, target_type = JIRA_PRODUCTS[product]

    # Act
    _save_workspace(integrations, product)

    # Assert
    link = integrations.client.get(f'{base}/workspaces/link').json()
    (event,) = _events(integrations)
    del event['event_id'], event['occurred_at'], event['request_id']
    assert event == {
        'action': 'integration.workspace.linked',
        'category': 'integration',
        'outcome': 'success',
        'actor_type': 'user',
        'actor_user_id': str(integrations.owner.id),
        'actor_email': 'olivia@acme.org',
        'actor_role': 'owner',
        'auth_method': 'session',
        'target_type': target_type,
        'target_id': str(link['workspace']['id']),
        'target_name': workspace,
        'changes': [
            {'field': 'status', 'old': None, 'new': 'active'},
            {'field': 'svc_acc_email', 'old': None, 'new': 'bot@acme.org'},
        ],
        'metadata': {},
        'ip': 'testclient',
        'user_agent': 'audit-test/1.0',
        'source': 'app',
    }


@pytest.mark.asyncio
async def test_changing_a_jira_workspace_records_what_changed(integrations):
    # Arrange
    _save_workspace(integrations)

    # Act: another service account with its token, and the integration paused.
    _save_workspace(
        integrations,
        webhook_secret=None,
        svc_acc_email='bot2@acme.org',
        svc_acc_api_key='canary-new-token',
        is_active=False,
    )

    # Assert: the token is named, not shown.
    event = _events(integrations)[0]
    assert event['action'] == 'integration.workspace.updated'
    assert event['target_name'] == JIRA_SITE
    assert event['changes'] == [
        {'field': 'status', 'old': 'active', 'new': 'inactive'},
        {'field': 'svc_acc_email', 'old': 'bot@acme.org', 'new': 'bot2@acme.org'},
        {'field': 'svc_acc_api_key'},
    ]


@pytest.mark.asyncio
async def test_saving_a_jira_workspace_unchanged_records_nothing(integrations):
    # Arrange
    _save_workspace(integrations)

    # Act: the form leaves the stored credentials blank.
    _save_workspace(integrations, webhook_secret=None, svc_acc_api_key=None)

    # Assert
    assert _actions(integrations) == ['integration.workspace.linked']


@pytest.mark.asyncio
@pytest.mark.parametrize('product', ['jira', 'jira-dc'])
async def test_unlinking_a_jira_workspace_is_recorded(integrations, product):
    # Arrange
    base, workspace, target_type = JIRA_PRODUCTS[product]
    _save_workspace(integrations, product)

    # Act
    response = integrations.client.post(f'{base}/workspaces/unlink')

    # Assert
    assert response.status_code == 200, response.text
    event = _events(integrations)[0]
    assert event['action'] == 'integration.workspace.unlinked'
    assert (event['target_type'], event['target_name']) == (target_type, workspace)
    assert event['changes'] == []


@pytest.mark.asyncio
async def test_a_member_linking_their_own_jira_account_records_nothing(integrations):
    # Arrange
    _save_workspace(integrations)
    integrations.session.user = integrations.member

    # Act
    linked = integrations.client.post(
        '/integration/jira/workspaces/link', json={'workspace_name': JIRA_SITE}
    )
    unlinked = integrations.client.post('/integration/jira/workspaces/unlink')

    # Assert
    integrations.session.user = integrations.owner
    assert (linked.status_code, unlinked.status_code) == (200, 200)
    assert _actions(integrations) == ['integration.workspace.linked']


@pytest.mark.asyncio
@pytest.mark.parametrize('product', ['jira', 'jira-dc'])
async def test_a_workspace_saved_after_the_sign_in_at_jira_names_who_started_it(
    integrations, product
):
    # Arrange: the save itself only starts the sign-in at Jira.
    integrations.use_oauth()
    _save_workspace(integrations, product)

    # Act: the browser comes back without its session cookie.
    response = _return_from_jira(integrations, product)

    # Assert
    assert response.status_code == 302, response.text
    (event,) = _events(integrations)
    assert event['action'] == 'integration.workspace.linked'
    assert event['target_name'] == JIRA_PRODUCTS[product][1]
    assert (event['actor_email'], event['actor_role']) == ('olivia@acme.org', 'owner')
    assert event['auth_method'] is None


@pytest.mark.asyncio
async def test_a_webhook_installed_in_jira_data_center_is_named_on_the_event(
    integrations,
):
    # Act: the save installs the webhook with a Jira admin's token.
    _save_workspace(integrations, 'jira-dc', admin_api_key=ADMIN_TOKEN)

    # Assert
    (event,) = _events(integrations)
    assert event['action'] == 'integration.workspace.linked'
    assert {'field': 'webhook', 'old': None, 'new': 'installed'} in event['changes']


@pytest.mark.asyncio
async def test_a_workspace_whose_jira_webhook_cannot_be_installed_is_recorded_inactive(
    integrations,
):
    # Arrange
    integrations.jira_dc_webhooks.register_webhook.side_effect = RuntimeError

    # Act
    _save_workspace(integrations, 'jira-dc', admin_api_key=ADMIN_TOKEN)

    # Assert: the event shows the status that was stored, not the one asked for.
    (event,) = _events(integrations)
    assert event['changes'] == [
        {'field': 'status', 'old': None, 'new': 'inactive'},
        {'field': 'svc_acc_email', 'old': None, 'new': 'bot@acme.org'},
    ]


@pytest.mark.asyncio
async def test_a_jira_data_center_workspace_stored_before_its_save_fails_is_recorded(
    integrations,
):
    # Arrange: the Owner's own Jira link is to another workspace.
    _save_workspace(integrations, 'jira-dc')

    # Act: the second workspace is stored, then the Owner's link to it is refused.
    response = integrations.client.post(
        '/integration/jira-dc/workspaces',
        json={
            'workspace_name': 'jira2.acme.org',
            'webhook_secret': WEBHOOK_SECRET,
            'svc_acc_email': 'bot@acme.org',
            'svc_acc_api_key': SERVICE_TOKEN,
            'is_active': True,
        },
    )

    # Assert
    assert response.status_code == 400, response.text
    assert [(e['action'], e['target_name']) for e in _events(integrations)] == [
        ('integration.workspace.linked', 'jira2.acme.org'),
        ('integration.workspace.linked', JIRA_DC_HOST),
    ]


@pytest.mark.asyncio
async def test_pausing_a_jira_data_center_workspace_records_the_old_and_new_status(
    integrations,
):
    # Arrange
    _save_workspace(integrations, 'jira-dc')

    # Act
    response = integrations.client.post(
        '/integration/jira-dc/workspaces/status',
        json={'workspace_name': JIRA_DC_HOST, 'is_active': False},
    )

    # Assert
    assert response.status_code == 200, response.text
    event = _events(integrations)[0]
    assert event['action'] == 'integration.workspace.updated'
    assert event['changes'] == [{'field': 'status', 'old': 'active', 'new': 'inactive'}]


@pytest.mark.asyncio
async def test_a_webhook_removed_from_jira_data_center_is_named_on_the_event(
    integrations,
):
    # Arrange
    _save_workspace(integrations, 'jira-dc')

    # Act: the unlink removes the webhook with a Jira admin's token.
    integrations.client.post(
        '/integration/jira-dc/workspaces/unlink', json={'admin_api_key': ADMIN_TOKEN}
    )

    # Assert
    event = _events(integrations)[0]
    assert event['action'] == 'integration.workspace.unlinked'
    assert event['changes'] == [{'field': 'webhook', 'old': None, 'new': 'removed'}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('path', 'call', 'target'),
    [
        (
            '/integration/gitlab/reinstall-webhook',
            {'json': {'resource': {'type': 'project', 'id': '123'}}},
            'gitlab/project/123',
        ),
        (
            '/integration/azure-devops/reinstall-webhook',
            {'params': {'organization': 'acme'}},
            'azure_devops/Acme',
        ),
        (
            '/integration/bitbucket-dc/enroll-webhook',
            {'json': BITBUCKET_REPO},
            BITBUCKET_WEBHOOK,
        ),
        (
            '/integration/bitbucket-dc/reinstall-webhook',
            {'json': BITBUCKET_REPO},
            BITBUCKET_WEBHOOK,
        ),
    ],
)
async def test_installing_a_git_provider_webhook_is_recorded(
    integrations, path, call, target
):
    # Act
    response = integrations.client.post(path, **call)

    # Assert
    assert response.status_code == 200, response.text
    (event,) = _events(integrations)
    assert event['action'] == 'integration.webhook.installed'
    assert (event['target_type'], event['target_id'], event['target_name']) == (
        'integration_webhook',
        target,
        target,
    )
    assert (event['actor_email'], event['ip']) == ('olivia@acme.org', 'testclient')
    assert event['changes'] == []


@pytest.mark.asyncio
async def test_saving_a_bitbucket_data_center_webhook_id_is_recorded(integrations):
    # Arrange
    integrations.client.post(
        '/integration/bitbucket-dc/enroll-webhook', json=BITBUCKET_REPO
    )

    # Act
    response = integrations.client.patch(
        '/integration/bitbucket-dc/webhook-id',
        json=BITBUCKET_REPO | {'webhook_id': '42'},
    )

    # Assert
    assert response.status_code == 200, response.text
    event = _events(integrations)[0]
    assert event['action'] == 'integration.webhook.updated'
    assert event['target_name'] == BITBUCKET_WEBHOOK
    assert event['changes'] == [{'field': 'webhook_id'}]


@pytest.mark.asyncio
async def test_removing_a_bitbucket_data_center_webhook_is_recorded(integrations):
    # Arrange
    integrations.client.post(
        '/integration/bitbucket-dc/enroll-webhook', json=BITBUCKET_REPO
    )

    # Act
    response = integrations.client.post(
        '/integration/bitbucket-dc/uninstall-webhook', json=BITBUCKET_REPO
    )

    # Assert
    assert response.status_code == 200, response.text
    event = _events(integrations)[0]
    assert event['action'] == 'integration.webhook.removed'
    assert event['target_name'] == BITBUCKET_WEBHOOK


@pytest.mark.asyncio
async def test_removing_an_azure_devops_webhook_is_recorded(integrations):
    # Arrange: the organization has the hook that OpenHands installs.
    integrations.azure.list_service_hook_subscriptions.return_value = [
        {
            'id': 'pr-hook',
            'eventType': azure_devops.AZURE_DEVOPS_PR_COMMENT_EVENT,
            'consumerInputs': {'url': azure_devops.azure_devops_webhook_url()},
        }
    ]

    # Act
    response = integrations.client.post(
        '/integration/azure-devops/uninstall-webhook', params={'organization': 'acme'}
    )

    # Assert
    assert response.status_code == 200, response.text
    (event,) = _events(integrations)
    assert event['action'] == 'integration.webhook.removed'
    assert event['target_name'] == 'azure_devops/Acme'


@pytest.mark.asyncio
async def test_azure_devops_hooks_deleted_before_a_failure_are_recorded(
    integrations,
):
    # Arrange: two hooks, and Azure fails to delete the second.
    webhook_url = azure_devops.azure_devops_webhook_url()
    integrations.azure.list_service_hook_subscriptions.return_value = [
        {
            'id': 'pr-hook',
            'eventType': azure_devops.AZURE_DEVOPS_PR_COMMENT_EVENT,
            'consumerInputs': {'url': webhook_url},
        },
        {
            'id': 'work-hook',
            'eventType': azure_devops.AZURE_DEVOPS_WORK_ITEM_COMMENT_EVENT,
            'consumerInputs': {'url': webhook_url},
        },
    ]
    integrations.azure.delete_service_hook_subscription.side_effect = [
        None,
        RuntimeError('Azure DevOps is unavailable'),
    ]

    # Act
    response = integrations.client.post(
        '/integration/azure-devops/uninstall-webhook', params={'organization': 'acme'}
    )

    # Assert
    assert response.status_code == 500, response.text
    (event,) = _events(integrations)
    assert event['action'] == 'integration.webhook.removed'
    assert event['target_name'] == 'azure_devops/Acme'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('path', 'call'),
    [
        ('/integration/bitbucket-dc/uninstall-webhook', {'json': BITBUCKET_REPO}),
        (
            '/integration/azure-devops/uninstall-webhook',
            {'params': {'organization': 'acme'}},
        ),
    ],
)
async def test_removing_a_webhook_that_is_not_installed_records_nothing(
    integrations, path, call
):
    # Act
    response = integrations.client.post(path, **call)

    # Assert
    assert response.status_code == 200, response.text
    assert _events(integrations) == []


@pytest.mark.asyncio
async def test_integration_credentials_are_never_recorded(integrations, audit_stream):
    # Arrange
    audit_stream.set_level(logging.DEBUG)
    integrations.use_oauth()

    # Act: a workspace linked through the sign-in at Jira with its webhook
    # installed, new credentials saved for it, and a Bitbucket secret generated.
    _save_workspace(integrations, 'jira-dc', admin_api_key=ADMIN_TOKEN)
    _return_from_jira(integrations, 'jira-dc')
    _save_workspace(
        integrations,
        'jira-dc',
        webhook_secret='canary-new-secret',
        svc_acc_api_key='canary-new-token',
    )
    _return_from_jira(integrations, 'jira-dc')
    bitbucket_secret = integrations.client.post(
        '/integration/bitbucket-dc/enroll-webhook', json=BITBUCKET_REPO
    ).json()['webhook_secret']

    # Assert: the table, the API and the log stream each hold the events, and
    # none of them holds a secret, a token or a key.
    async with integrations.session_maker() as session:
        rows = await session.scalars(
            text('SELECT row_to_json(event)::text FROM audit_event event')
        )
        stored = ''.join(rows)
    listed = json.dumps(_events(integrations))
    logged = json.dumps([vars(line) for line in audit_stream.records], default=str)
    for recorded in (stored, listed, logged):
        for action in (
            'integration.workspace.linked',
            'integration.workspace.updated',
            'integration.webhook.installed',
        ):
            assert action in recorded
        for credential in (
            WEBHOOK_SECRET,
            SERVICE_TOKEN,
            ADMIN_TOKEN,
            OAUTH_TOKEN,
            'canary-new-secret',
            'canary-new-token',
            bitbucket_secret,
        ):
            assert credential not in recorded


SERVICE_KEY = 'test-service-key'
SERVICE_EVENTS_URL = '/api/service/audit-events'
AUTOMATION_ID = str(uuid4())


@pytest.fixture
def automations(team, monkeypatch):
    """``team``, with the automation service reporting the changes made in it.

    The service authenticates with its key and names who made each change.
    """
    monkeypatch.setattr('server.routes.service.AUTOMATIONS_SERVICE_KEY', SERVICE_KEY)
    team.client.app.include_router(service_router)
    return team


def _report(team, *, client=None, key=SERVICE_KEY, **fields):
    """The automation service reports that the Owner edited an automation.

    ``fields`` replace parts of that event.
    """
    event = {
        'event_id': str(uuid4()),
        'occurred_at': '2026-12-01T08:30:00+00:00',
        'org_id': str(team.org.id),
        'action': 'automation.updated',
        'category': 'automation',
        'actor_user_id': str(team.owner.id),
        'target_type': 'automation',
        'target_id': AUTOMATION_ID,
        'target_name': 'Daily digest',
        'changes': [{'field': 'name'}, {'field': 'trigger'}],
    } | fields
    return (client or team.client).post(
        SERVICE_EVENTS_URL, json=event, headers={'X-Service-API-Key': key}
    )


@pytest.mark.asyncio
async def test_a_change_a_service_reports_is_recorded_as_the_users_own(automations):
    # Arrange
    event_id = str(uuid4())

    # Act
    response = _report(automations, event_id=event_id)

    # Assert: the actor is read from the user's account, the time is the one
    # the service gives, and the service's address and client are not recorded.
    assert response.status_code == 204, response.text
    (event,) = _events(automations)
    del event['request_id']
    assert datetime.fromisoformat(event.pop('occurred_at')) == datetime(
        2026, 12, 1, 8, 30, tzinfo=UTC
    )
    assert event == {
        'event_id': event_id,
        'action': 'automation.updated',
        'category': 'automation',
        'outcome': 'success',
        'actor_type': 'user',
        'actor_user_id': str(automations.owner.id),
        'actor_email': 'olivia@acme.org',
        'actor_role': 'owner',
        'auth_method': None,
        'target_type': 'automation',
        'target_id': AUTOMATION_ID,
        'target_name': 'Daily digest',
        'changes': [{'field': 'name'}, {'field': 'trigger'}],
        'metadata': {},
        'ip': None,
        'user_agent': None,
        'source': 'automations-service',
    }


@pytest.mark.asyncio
async def test_a_value_a_service_reports_is_never_recorded(automations, audit_stream):
    # Act
    response = _report(
        automations,
        changes=[{'field': 'prompt', 'old': SECRET_VALUE, 'new': f'{SECRET_VALUE}-2'}],
    )

    # Assert: the table and the log stream name the field, and hold no value.
    assert response.status_code == 204, response.text
    (event,) = _events(automations)
    assert event['changes'] == [{'field': 'prompt'}]
    logged = json.dumps([vars(line) for line in audit_stream.records], default=str)
    assert 'automation.updated' in logged
    assert SECRET_VALUE not in logged


@pytest.mark.asyncio
@pytest.mark.parametrize('actor_type', ['system', 'git_sync'])
async def test_a_reported_change_that_no_user_made_has_no_actor(
    automations, actor_type
):
    # Act
    response = _report(
        automations,
        action='automation.disabled',
        actor_user_id=None,
        actor_type=actor_type,
    )

    # Assert
    assert response.status_code == 204, response.text
    (event,) = _events(automations)
    assert event['actor_type'] == actor_type
    assert (event['actor_user_id'], event['actor_email'], event['actor_role']) == (
        None,
        None,
        None,
    )


@pytest.mark.asyncio
async def test_a_reported_change_by_a_service_account_is_recorded_as_one(automations):
    # Arrange
    bot = automations.create_user(
        account_type='service', display_name='CI bot', current_org_id=automations.org.id
    )

    # Act
    response = _report(automations, actor_user_id=str(bot.id))

    # Assert
    assert response.status_code == 204, response.text
    (event,) = _events(automations)
    assert (event['actor_type'], event['actor_user_id']) == (
        'service_account',
        str(bot.id),
    )


@pytest.mark.asyncio
async def test_a_reported_change_by_a_super_admin_outside_the_org_names_that_role(
    automations, monkeypatch
):
    # Arrange
    root = automations.create_user(email='root@acme.org')
    monkeypatch.setattr(
        'server.auth.authorization.get_user_super_role',
        AsyncMock(return_value=SimpleNamespace(name='admin')),
    )

    # Act
    response = _report(automations, actor_user_id=str(root.id))

    # Assert
    assert response.status_code == 204, response.text
    (event,) = _events(automations)
    assert (event['actor_email'], event['actor_role']) == (
        'root@acme.org',
        'superadmin',
    )


@pytest.mark.asyncio
async def test_a_reported_change_by_a_user_who_was_deleted_since_is_still_recorded(
    automations,
):
    # Arrange
    deleted_user_id = str(uuid4())

    # Act
    response = _report(automations, actor_user_id=deleted_user_id)

    # Assert
    assert response.status_code == 204, response.text
    (event,) = _events(automations)
    assert (event['actor_type'], event['actor_user_id']) == ('user', deleted_user_id)
    assert (event['actor_email'], event['actor_role']) == (None, None)


@pytest.mark.asyncio
async def test_a_change_reported_twice_is_recorded_once(automations):
    # Arrange
    event_id = str(uuid4())
    _report(automations, event_id=event_id)

    # Act
    response = _report(automations, event_id=event_id)

    # Assert
    assert response.status_code == 204, response.text
    assert [event['event_id'] for event in _events(automations)] == [event_id]


@pytest.mark.asyncio
@pytest.mark.parametrize('key', ['', 'wrong-key'])
async def test_a_report_without_the_service_key_is_refused(automations, key):
    # Act
    response = _report(automations, key=key)

    # Assert
    assert response.status_code == 401
    assert _events(automations) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'actor',
    [
        pytest.param({'actor_type': 'system'}, id='a user and a type'),
        pytest.param({'actor_user_id': None}, id='neither'),
        pytest.param(
            {'actor_user_id': None, 'actor_type': 'anonymous'},
            id='a type a service cannot report',
        ),
    ],
)
async def test_a_report_names_a_user_or_what_else_made_the_change(automations, actor):
    # Act
    response = _report(automations, **actor)

    # Assert
    assert response.status_code == 422
    assert _events(automations) == []


@pytest.mark.asyncio
async def test_a_report_that_cannot_be_stored_is_not_acknowledged(
    automations, monkeypatch
):
    # Arrange
    monkeypatch.setattr(
        AuditEventStore,
        'insert',
        AsyncMock(side_effect=RuntimeError('the database is down')),
    )
    client = TestClient(automations.client.app, raise_server_exceptions=False)

    # Act
    response = _report(automations, client=client)

    # Assert: the service keeps the event and sends it again.
    assert response.status_code == 500
