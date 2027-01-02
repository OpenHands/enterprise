"""Cyber's domain routes against a real PostgreSQL database.

DNS is the only thing faked, and every name is a reserved one.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from openhands.app_server.sandbox.sandbox_router import sandbox_service_dependency
from openhands.app_server.user_auth import get_user_id, reject_service_account
from server.auth.org_context import resolve_effective_org_id
from server.cyber.safety.authorization import AUTHORIZATION_TEXT_VERSION
from server.flavors.registry import FLAVORS
from server.routes.cyber import cyber_router, get_txt_resolver
from server.services.audit_service import (
    CYBER_AUTHORIZATION_CONFIRMED,
    CYBER_DOMAIN_ADDED,
    CYBER_RUN_STOPPED,
)
from storage.cyber_store import CyberStore

USER_ID = str(uuid.uuid4())


class _Dns:
    """A stand-in for DNS: the TXT records it holds, or a failure to answer."""

    def __init__(self):
        self.records: dict[str, list[str]] = {}
        self.failure: Exception | None = None

    async def txt(self, name: str) -> list[str]:
        if self.failure:
            raise self.failure
        return self.records.get(name, [])


@pytest.fixture(autouse=True)
def database(async_session_maker, monkeypatch):
    monkeypatch.setattr('storage.cyber_store.a_session_maker', async_session_maker)


@pytest.fixture
async def cyber(create_org, monkeypatch):
    """The routes as a member of an organization who was invited to Cyber."""
    org = create_org()
    dns = _Dns()
    invited = AsyncMock(return_value=[FLAVORS['cyber']])
    audit = AsyncMock()
    user_auth = MagicMock()
    user_auth.get_user_email = AsyncMock(return_value='sam@example.com')
    for name, stand_in in {
        'get_user_org_role': AsyncMock(return_value=MagicMock()),
        'get_user_auth': AsyncMock(return_value=user_auth),
        'enabled_flavors': invited,
        'check_rate_limit_by_user_id': AsyncMock(),
        'record_audit_event': audit,
    }.items():
        monkeypatch.setattr(f'server.routes.cyber.{name}', stand_in)

    app = FastAPI()
    app.include_router(cyber_router)
    app.dependency_overrides[get_user_id] = lambda: USER_ID
    app.dependency_overrides[resolve_effective_org_id] = lambda: org.id
    app.dependency_overrides[reject_service_account] = lambda: None
    app.dependency_overrides[get_txt_resolver] = lambda: dns
    sandboxes = MagicMock()
    sandboxes.pause_sandbox = AsyncMock(return_value=True)
    app.dependency_overrides[sandbox_service_dependency.dependency] = lambda: sandboxes
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url='http://test'
    ) as client:
        yield SimpleNamespace(
            client=client,
            org=org,
            dns=dns,
            invited=invited,
            audit=audit,
            sandboxes=sandboxes,
        )


async def _add(cyber, hostname='app.example.com') -> dict:
    response = await cyber.client.post(
        '/api/v1/cyber/domains', json={'hostname': hostname}
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_a_new_domain_comes_with_the_record_to_add_and_is_not_verified(cyber):
    # Act
    domain = await _add(cyber, ' App.Example.com ')

    # Assert
    assert domain['hostname'] == 'app.example.com'
    assert domain['status'] == 'pending'
    assert domain['record_name'] == '_openhands-challenge.app.example.com'
    assert domain['record_value'].startswith('openhands-verify=')
    recorded = cyber.audit.await_args.kwargs
    assert recorded['action'] == CYBER_DOMAIN_ADDED
    assert recorded['target_name'] == 'app.example.com'
    assert recorded['org_id'] == cyber.org.id


@pytest.mark.parametrize('hostname', ['https://app.example.com', '*.example.com'])
async def test_only_one_exact_hostname_can_be_added(cyber, hostname):
    # Act
    response = await cyber.client.post(
        '/api/v1/cyber/domains', json={'hostname': hostname}
    )
    listed = await cyber.client.get('/api/v1/cyber/domains')

    # Assert
    assert response.status_code == 422
    assert listed.json()['items'] == []


async def test_a_domain_is_verified_once_its_record_is_found(cyber):
    # Arrange
    domain = await _add(cyber)
    url = f'/api/v1/cyber/domains/{domain["id"]}/check'

    # Act
    before = await cyber.client.post(url)
    cyber.dns.records[domain['record_name']] = [domain['record_value']]
    after = await cyber.client.post(url)

    # Assert
    assert before.json()['status'] == 'pending'
    assert before.json()['last_check_result'] == 'not_found'
    assert after.json()['status'] == 'verified'
    assert after.json()['expires_at'] is not None


async def test_a_lookup_without_an_answer_verifies_nothing(cyber):
    # Arrange
    domain = await _add(cyber)
    cyber.dns.failure = TimeoutError('no answer')

    # Act
    response = await cyber.client.post(f'/api/v1/cyber/domains/{domain["id"]}/check')
    listed = await cyber.client.get('/api/v1/cyber/domains')

    # Assert
    assert response.status_code == 503
    assert listed.json()['items'][0]['status'] == 'pending'


async def test_someone_who_was_not_invited_to_cyber_gets_nothing(cyber):
    # Arrange
    await _add(cyber)
    cyber.invited.return_value = []

    # Act
    response = await cyber.client.get('/api/v1/cyber/domains')

    # Assert
    assert response.status_code == 403


async def test_another_organizations_domain_cannot_be_reached(cyber, create_org):
    # Arrange
    theirs = await CyberStore().add_domain(
        create_org().id, uuid.uuid4(), 'shop.example.com', 'token-1'
    )

    # Act
    checked = await cyber.client.post(f'/api/v1/cyber/domains/{theirs.id}/check')
    removed = await cyber.client.delete(f'/api/v1/cyber/domains/{theirs.id}')
    listed = await cyber.client.get('/api/v1/cyber/domains')

    # Assert
    assert checked.status_code == 404
    assert removed.status_code == 404
    assert listed.json()['items'] == []


async def test_a_confirmation_is_recorded_for_the_current_wording_only(cyber):
    # Arrange
    domain = await _add(cyber)
    url = f'/api/v1/cyber/domains/{domain["id"]}/authorizations'

    # Act
    stale = await cyber.client.post(url, json={'text_version': 'an-older-wording'})
    current = await cyber.client.post(
        url, json={'text_version': AUTHORIZATION_TEXT_VERSION}
    )
    listed = await cyber.client.get('/api/v1/cyber/domains')

    # Assert
    assert stale.status_code == 409
    assert current.status_code == 201
    assert listed.json()['items'][0]['authorized'] is True
    recorded = cyber.audit.await_args.kwargs
    assert recorded['action'] == CYBER_AUTHORIZATION_CONFIRMED
    assert recorded['user_id'] == USER_ID


async def test_a_removed_domain_is_gone(cyber):
    # Arrange
    domain = await _add(cyber)

    # Act
    removed = await cyber.client.delete(f'/api/v1/cyber/domains/{domain["id"]}')
    listed = await cyber.client.get('/api/v1/cyber/domains')

    # Assert
    assert removed.status_code == 204
    assert listed.json()['items'] == []


# --- Security tests and their findings ---


async def _running_test(org_id, findings=()):
    """A running security test with findings, stored as the server stores them."""
    store = CyberStore()
    user_id = uuid.UUID(USER_ID)
    domain = await store.add_domain(org_id, user_id, 'app.example.com', 'token-1')
    authorization = await store.add_authorization(domain, user_id, 'wording-1')
    run = await store.create_run(
        domain=domain,
        user_id=user_id,
        conversation_id=uuid.uuid4(),
        authorization_id=authorization.id,
        gateway_token_digest=uuid.uuid4().hex,
    )
    await store.mark_run_running(run.id, 'sandbox-1', run.created_at)
    for title, severity, confidence in findings:
        await store.add_finding(
            run,
            title=title,
            severity=severity,
            confidence=confidence,
            location='https://app.example.com/',
            summary=f'{title}.',
        )
    return run


async def test_a_tests_findings_come_most_serious_first(cyber):
    # Arrange
    run = await _running_test(
        cyber.org.id,
        [
            ('Old TLS versions are still accepted', 'low', 'confirmed'),
            ('Environment file is publicly readable', 'critical', 'confirmed'),
            ('Admin page opens without signing in', 'high', 'likely'),
        ],
    )

    # Act
    by_conversation = await cyber.client.get(
        f'/api/v1/cyber/runs/by-conversation/{run.conversation_id}'
    )
    findings = await cyber.client.get(f'/api/v1/cyber/runs/{run.id}/findings')

    # Assert
    assert by_conversation.json()['status'] == 'running'
    assert [item['severity'] for item in findings.json()['items']] == [
        'critical',
        'high',
        'low',
    ]
    assert findings.json()['open_count'] == 3


async def test_another_organizations_test_and_findings_cannot_be_read(
    cyber, create_org
):
    # Arrange
    theirs = await _running_test(
        create_org().id, [('Backup folder lists its files', 'high', 'confirmed')]
    )

    # Act
    responses = [
        await cyber.client.get(f'/api/v1/cyber/runs/{theirs.id}/findings'),
        await cyber.client.get(f'/api/v1/cyber/runs/{theirs.id}/report'),
        await cyber.client.post(f'/api/v1/cyber/runs/{theirs.id}/stop'),
        await cyber.client.get(
            f'/api/v1/cyber/runs/by-conversation/{theirs.conversation_id}'
        ),
    ]
    listed = await cyber.client.get('/api/v1/cyber/findings')

    # Assert
    assert [response.status_code for response in responses] == [404, 404, 404, 404]
    assert listed.json()['items'] == []


async def test_stopping_a_test_ends_it_at_once_and_pauses_its_sandbox(cyber):
    # Arrange
    run = await _running_test(cyber.org.id)

    # Act
    stopped = await cyber.client.post(f'/api/v1/cyber/runs/{run.id}/stop')

    # Assert
    assert stopped.json()['status'] == 'stopped'
    assert stopped.json()['stop_reason'] == 'user'
    assert stopped.json()['ended_at'] is not None
    cyber.sandboxes.pause_sandbox.assert_awaited_once_with('sandbox-1')
    assert cyber.audit.await_args.kwargs['action'] == CYBER_RUN_STOPPED


async def test_the_report_of_a_test_is_a_file_with_its_findings(cyber):
    # Arrange
    run = await _running_test(
        cyber.org.id,
        [('Environment file is publicly readable', 'critical', 'confirmed')],
    )

    # Act
    report = await cyber.client.get(f'/api/v1/cyber/runs/{run.id}/report')

    # Assert
    assert report.headers['content-type'].startswith('text/markdown')
    assert 'attachment' in report.headers['content-disposition']
    assert '## 1. Environment file is publicly readable' in report.text


async def test_a_dismissed_finding_no_longer_counts_as_open(cyber):
    # Arrange
    run = await _running_test(
        cyber.org.id, [('Server tells its exact version', 'info', 'confirmed')]
    )
    listed = await cyber.client.get(f'/api/v1/cyber/runs/{run.id}/findings')
    finding_id = listed.json()['items'][0]['id']

    # Act
    dismissed = await cyber.client.patch(
        f'/api/v1/cyber/findings/{finding_id}', json={'status': 'dismissed'}
    )
    after = await cyber.client.get('/api/v1/cyber/findings')

    # Assert
    assert dismissed.json()['status'] == 'dismissed'
    assert after.json()['open_count'] == 0
    # The record says that a finding changed, not what it is about.
    assert cyber.audit.await_args.kwargs['target_name'] is None
