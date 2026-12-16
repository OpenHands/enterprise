"""GitLab relay leases and the immutable sandbox GitLab mode, on PostgreSQL."""

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError

from openhands.app_server.sandbox.sandbox_store import (
    SandboxGitLabAccess,
    StoredSandbox,
)
from storage.gitlab_relay_lease import GitLabRelayLease
from storage.gitlab_relay_lease_store import (
    GitLabRelayLeaseStore,
    LeaseScope,
    lease_digest,
)


@pytest.fixture(autouse=True)
def database(async_session_maker, monkeypatch):
    monkeypatch.setattr(
        'storage.gitlab_relay_lease_store.a_session_maker', async_session_maker
    )


@pytest.fixture
def owner(create_user):
    return create_user()


@pytest.fixture
def add_sandbox(async_session_maker, owner):
    async def _add(sandbox_id=None, access=SandboxGitLabAccess.BROKERED, user=None):
        user = user or owner
        row = StoredSandbox(
            id=sandbox_id or f'sb-{uuid.uuid4().hex[:8]}',
            created_by_user_id=str(user.id),
            credential_org_id=user.current_org_id,
            sandbox_spec_id='spec',
            gitlab_access=access.value,
        )
        async with async_session_maker() as session:
            session.add(row)
            await session.commit()
        return row.id

    return _add


def _scope(owner, sandbox_id, access='read'):
    return LeaseScope(
        user_id=owner.id,
        org_id=owner.current_org_id,
        conversation_id=uuid.uuid4(),
        sandbox_id=sandbox_id,
        git_provider_id=None,
        gitlab_host='gitlab.example.com',
        project_id=42,
        project_path='group/project',
        access=access,
    )


async def test_existing_and_default_rows_are_direct(async_session_maker, owner):
    async with async_session_maker() as session:
        session.add(
            StoredSandbox(
                id='legacy',
                created_by_user_id=str(owner.id),
                sandbox_spec_id='spec',
            )
        )
        await session.commit()

    record = await GitLabRelayLeaseStore.get_sandbox_record('legacy')

    assert record.gitlab_access == 'direct'


@pytest.mark.parametrize(
    ('start', 'change'),
    [('direct', 'brokered'), ('brokered', 'direct')],
    ids=['no-promotion', 'no-demotion'],
)
async def test_the_gitlab_mode_never_changes(
    async_session_maker, add_sandbox, start, change
):
    sandbox_id = await add_sandbox(access=SandboxGitLabAccess(start))

    with pytest.raises(DBAPIError, match='immutable'):
        async with async_session_maker() as session:
            await session.execute(
                update(StoredSandbox)
                .where(StoredSandbox.id == sandbox_id)
                .values(gitlab_access=change)
            )
            await session.commit()

    record = await GitLabRelayLeaseStore.get_sandbox_record(sandbox_id)
    assert record.gitlab_access == start


async def test_other_columns_of_a_sandbox_still_update(
    async_session_maker, add_sandbox
):
    sandbox_id = await add_sandbox()

    async with async_session_maker() as session:
        await session.execute(
            update(StoredSandbox)
            .where(StoredSandbox.id == sandbox_id)
            .values(lifecycle_state='paused')
        )
        await session.commit()


async def test_an_unknown_mode_is_rejected(async_session_maker, owner):
    with pytest.raises(DBAPIError):
        async with async_session_maker() as session:
            await session.execute(
                text(
                    'INSERT INTO v1_remote_sandbox '
                    '(id, created_by_user_id, sandbox_spec_id, gitlab_access) '
                    "VALUES ('x', :user, 'spec', 'promoted')"
                ),
                {'user': str(owner.id)},
            )
            await session.commit()


async def test_a_lease_is_stored_by_digest_and_found_by_value(
    async_session_maker, owner, add_sandbox
):
    sandbox_id = await add_sandbox()

    lease, row = await GitLabRelayLeaseStore.mint(
        _scope(owner, sandbox_id), 'pod-1', timedelta(hours=1)
    )

    assert len(lease) >= 40
    async with async_session_maker() as session:
        stored = (await session.scalars(select(GitLabRelayLease))).all()
    assert [r.lease_digest for r in stored] == [lease_digest(lease)]
    assert lease not in repr(stored[0].__dict__)
    found = await GitLabRelayLeaseStore.get_active(lease)
    assert found.id == row.id
    assert found.pod_uid == 'pod-1'
    assert found.project_id == 42
    assert await GitLabRelayLeaseStore.get_active(lease + 'x') is None
    assert await GitLabRelayLeaseStore.get_active('') is None


async def test_a_new_lease_revokes_the_previous_one(owner, add_sandbox):
    sandbox_id = await add_sandbox()
    first, _ = await GitLabRelayLeaseStore.mint(
        _scope(owner, sandbox_id), 'pod-1', timedelta(hours=1)
    )

    second, row = await GitLabRelayLeaseStore.mint(
        _scope(owner, sandbox_id), 'pod-2', timedelta(hours=1)
    )

    assert await GitLabRelayLeaseStore.get_active(first) is None
    assert (await GitLabRelayLeaseStore.get_active(second)).pod_uid == 'pod-2'
    latest = await GitLabRelayLeaseStore.get_latest_for_sandbox(sandbox_id)
    assert latest.id == row.id


async def test_revoked_and_expired_leases_are_inactive(owner, add_sandbox):
    sandbox_id = await add_sandbox()
    revoked, _ = await GitLabRelayLeaseStore.mint(
        _scope(owner, sandbox_id), 'pod-1', timedelta(hours=1)
    )

    assert await GitLabRelayLeaseStore.revoke_for_sandbox(sandbox_id) == 1
    assert await GitLabRelayLeaseStore.get_active(revoked) is None
    # The project choice survives for an owner resume.
    assert await GitLabRelayLeaseStore.get_latest_for_sandbox(sandbox_id)

    expired, _ = await GitLabRelayLeaseStore.mint(
        _scope(owner, sandbox_id), 'pod-1', timedelta(seconds=-1)
    )
    assert await GitLabRelayLeaseStore.get_active(expired) is None


async def test_a_lease_needs_a_pod_and_a_known_access(owner, add_sandbox):
    sandbox_id = await add_sandbox()

    with pytest.raises(ValueError):
        await GitLabRelayLeaseStore.mint(
            _scope(owner, sandbox_id), '', timedelta(hours=1)
        )
    with pytest.raises(ValueError):
        await GitLabRelayLeaseStore.mint(
            _scope(owner, sandbox_id, access='admin'), 'pod', timedelta(hours=1)
        )


async def test_deleting_the_sandbox_deletes_its_leases(
    async_session_maker, owner, add_sandbox
):
    sandbox_id = await add_sandbox()
    lease, _ = await GitLabRelayLeaseStore.mint(
        _scope(owner, sandbox_id), 'pod-1', timedelta(hours=1)
    )

    async with async_session_maker() as session:
        await session.execute(
            text('DELETE FROM v1_remote_sandbox WHERE id = :id'), {'id': sandbox_id}
        )
        await session.commit()

    assert await GitLabRelayLeaseStore.get_active(lease) is None


async def test_user_has_brokered_sandbox(owner, add_sandbox, create_user):
    other = create_user()
    await add_sandbox(access=SandboxGitLabAccess.DIRECT)
    assert not await GitLabRelayLeaseStore.user_has_brokered_sandbox(str(owner.id))

    await add_sandbox(access=SandboxGitLabAccess.BROKERED)

    assert await GitLabRelayLeaseStore.user_has_brokered_sandbox(str(owner.id))
    assert not await GitLabRelayLeaseStore.user_has_brokered_sandbox(str(other.id))


async def test_user_has_brokered_sandbox_in_one_credential_org(owner, add_sandbox):
    await add_sandbox(access=SandboxGitLabAccess.BROKERED)

    assert await GitLabRelayLeaseStore.user_has_brokered_sandbox(
        str(owner.id), credential_org_id=owner.current_org_id
    )
    assert not await GitLabRelayLeaseStore.user_has_brokered_sandbox(
        str(owner.id), credential_org_id=uuid.uuid4()
    )
