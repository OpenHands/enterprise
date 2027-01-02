"""Whether a security test may start (``server.cyber.safety.run_guard``)."""

import uuid
from datetime import datetime, timezone

import pytest

from server.cyber.safety import run_guard
from server.cyber.safety.authorization import AUTHORIZATION_TEXT_VERSION
from server.cyber.safety.run_guard import RunRefused, approve_run
from server.cyber.safety.verification import CheckOutcome, record_name, record_value
from storage.cyber_store import CyberStore

HOSTNAME = 'app.example.com'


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
def store() -> CyberStore:
    return CyberStore()


@pytest.fixture
def dns() -> _Dns:
    return _Dns()


@pytest.fixture
async def verified(store, dns, create_org):
    """A domain whose record is in DNS, and a user who confirmed they may test it."""
    org = create_org()
    user_id = uuid.uuid4()
    domain = await store.add_domain(org.id, user_id, HOSTNAME, 'token-1')
    dns.records[record_name(HOSTNAME)] = [record_value('token-1')]
    await store.record_check(
        org.id, domain.id, CheckOutcome.FOUND, at=datetime.now(timezone.utc)
    )
    await store.add_authorization(domain, user_id, AUTHORIZATION_TEXT_VERSION)
    return org, user_id, domain


async def _approve(store, dns, org, user_id, domain_id):
    return await approve_run(
        store, dns, org_id=org.id, user_id=user_id, domain_id=domain_id
    )


async def test_a_verified_and_authorized_test_is_approved(store, dns, verified):
    # Arrange
    org, user_id, domain = verified

    # Act
    approval = await _approve(store, dns, org, user_id, domain.id)

    # Assert
    assert approval.domain.hostname == HOSTNAME
    assert approval.authorization.user_id == user_id


async def test_a_record_that_was_removed_refuses_the_test_whatever_was_stored(
    store, dns, verified
):
    # Arrange
    org, user_id, domain = verified
    dns.records.clear()

    # Act
    with pytest.raises(RunRefused) as refused:
        await _approve(store, dns, org, user_id, domain.id)

    # Assert
    assert refused.value.reason == run_guard.REASON_NOT_VERIFIED
    assert (await store.get_domain(org.id, domain.id)).status == 'lapsed'


async def test_a_lookup_that_fails_refuses_the_test(store, dns, verified):
    # Arrange
    org, user_id, domain = verified
    dns.failure = TimeoutError('no answer')

    # Act
    with pytest.raises(RunRefused) as refused:
        await _approve(store, dns, org, user_id, domain.id)

    # Assert
    assert refused.value.reason == run_guard.REASON_VERIFICATION_UNAVAILABLE


async def test_someone_who_has_not_confirmed_is_refused(store, dns, verified):
    # Arrange
    org, _, domain = verified

    # Act
    with pytest.raises(RunRefused) as refused:
        await _approve(store, dns, org, uuid.uuid4(), domain.id)

    # Assert
    assert refused.value.reason == run_guard.REASON_NOT_AUTHORIZED


async def test_another_organizations_domain_is_refused(
    store, dns, verified, create_org
):
    # Arrange
    _, user_id, domain = verified
    other = create_org()

    # Act
    with pytest.raises(RunRefused) as refused:
        await _approve(store, dns, other, user_id, domain.id)

    # Assert
    assert refused.value.reason == run_guard.REASON_UNKNOWN_DOMAIN


async def test_a_local_test_name_needs_no_record_but_must_resolve_locally(
    store, dns, create_org, monkeypatch
):
    # Arrange
    org = create_org()
    user_id = uuid.uuid4()
    domain = await store.add_domain(org.id, user_id, 'shop.test', 'token-1')
    await store.add_authorization(domain, user_id, AUTHORIZATION_TEXT_VERSION)
    monkeypatch.setenv('CYBER_LOCAL_TEST_HOSTNAMES', 'shop.test')
    monkeypatch.setattr(run_guard, 'WEB_HOST', 'localhost:3000')
    addresses = ['172.18.0.5']

    async def resolve(hostname: str) -> bool:
        return addresses == ['172.18.0.5']

    monkeypatch.setattr(run_guard, 'resolves_only_to_local_addresses', resolve)

    # Act
    approval = await _approve(store, dns, org, user_id, domain.id)
    addresses[0] = '203.0.113.7'
    with pytest.raises(RunRefused):
        await _approve(store, dns, org, user_id, domain.id)

    # Assert
    assert approval.domain.local_test is True


async def test_the_local_setting_does_nothing_on_a_server_at_a_real_address(
    store, dns, create_org, monkeypatch
):
    # Arrange
    org = create_org()
    user_id = uuid.uuid4()
    domain = await store.add_domain(org.id, user_id, 'shop.test', 'token-1')
    await store.add_authorization(domain, user_id, AUTHORIZATION_TEXT_VERSION)
    monkeypatch.setenv('CYBER_LOCAL_TEST_HOSTNAMES', 'shop.test')
    monkeypatch.setattr(run_guard, 'WEB_HOST', 'app.example.com')

    # Act
    with pytest.raises(RunRefused) as refused:
        await _approve(store, dns, org, user_id, domain.id)

    # Assert
    assert refused.value.reason == run_guard.REASON_NOT_VERIFIED
