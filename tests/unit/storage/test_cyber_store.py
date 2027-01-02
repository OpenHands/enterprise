"""Cyber storage against PostgreSQL: verification state, ownership, cleanup."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from server.cyber.safety.verification import CheckOutcome
from storage.cyber_store import (
    CyberDomainExistsError,
    CyberNotFoundError,
    CyberStore,
)
from storage.user_data_cleanup import delete_user_data

NOW = datetime(2027, 1, 2, 9, 41, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def database(async_session_maker, monkeypatch):
    monkeypatch.setattr('storage.cyber_store.a_session_maker', async_session_maker)


@pytest.fixture
def store() -> CyberStore:
    return CyberStore()


@pytest.fixture
def org(create_org):
    return create_org()


async def _added(store, org, hostname='app.example.com'):
    return await store.add_domain(org.id, uuid.uuid4(), hostname, 'token-1')


async def test_a_new_domain_is_not_verified(store, org):
    # Act
    domain = await _added(store, org)

    # Assert
    assert domain.status == 'pending'
    assert domain.expires_at is None


async def test_a_found_record_verifies_the_domain_for_ninety_days(store, org):
    # Arrange
    domain = await _added(store, org)

    # Act
    checked = await store.record_check(org.id, domain.id, CheckOutcome.FOUND, at=NOW)

    # Assert
    assert checked.status == 'verified'
    assert checked.verified_at == NOW
    assert checked.expires_at == NOW + timedelta(days=90)


async def test_a_missing_record_ends_the_verification(store, org):
    # Arrange
    domain = await _added(store, org)
    await store.record_check(org.id, domain.id, CheckOutcome.FOUND, at=NOW)

    # Act
    checked = await store.record_check(
        org.id, domain.id, CheckOutcome.NOT_FOUND, at=NOW + timedelta(days=1)
    )

    # Assert
    assert checked.status == 'lapsed'
    assert checked.last_check_result == 'not_found'


async def test_a_lookup_without_an_answer_says_nothing_about_the_record(store, org):
    # Arrange
    domain = await _added(store, org)
    await store.record_check(org.id, domain.id, CheckOutcome.FOUND, at=NOW)

    # Act
    checked = await store.record_check(
        org.id, domain.id, CheckOutcome.ERROR, at=NOW + timedelta(days=1)
    )

    # Assert
    assert checked.status == 'verified'
    assert checked.last_check_result == 'error'
    assert checked.expires_at == NOW + timedelta(days=90)


async def test_a_domain_is_only_visible_to_its_own_organization(store, org, create_org):
    # Arrange
    domain = await _added(store, org)
    other = create_org()

    # Act
    listed = await store.list_domains(other.id)
    with pytest.raises(CyberNotFoundError):
        await store.get_domain(other.id, domain.id)

    # Assert
    assert listed == []


async def test_an_organization_adds_a_hostname_once(store, org):
    # Arrange
    await _added(store, org)

    # Act
    with pytest.raises(CyberDomainExistsError):
        await _added(store, org)


async def test_a_confirmation_counts_only_in_the_wording_it_was_given_for(store, org):
    # Arrange
    domain = await _added(store, org)
    user_id = uuid.uuid4()
    await store.add_authorization(domain, user_id, 'wording-1')

    # Act
    same = await store.latest_authorization(
        org.id, user_id, domain.hostname, 'wording-1'
    )
    newer = await store.latest_authorization(
        org.id, user_id, domain.hostname, 'wording-2'
    )
    someone_else = await store.latest_authorization(
        org.id, uuid.uuid4(), domain.hostname, 'wording-1'
    )

    # Assert
    assert same is not None
    assert newer is None
    assert someone_else is None


async def test_deleting_a_user_keeps_the_organizations_domains(
    store, org, create_user, async_session_maker
):
    # Arrange
    user = create_user(current_org_id=org.id)
    domain = await store.add_domain(org.id, user.id, 'app.example.com', 't')

    # Act
    async with async_session_maker() as session:
        await delete_user_data(session, user.id)
        await session.commit()

    # Assert
    kept = await store.get_domain(org.id, domain.id)
    assert kept.created_by_user_id is None
