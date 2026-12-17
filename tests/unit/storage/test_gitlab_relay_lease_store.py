"""GitLab relay leases and the immutable sandbox GitLab mode, on PostgreSQL."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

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


async def test_retirement_is_run_scoped_and_cannot_reopen(
    async_session_maker, add_sandbox, owner, monkeypatch
):
    from server.gitlab_relay import automation_attempt

    monkeypatch.setattr(automation_attempt, 'a_session_maker', async_session_maker)
    first = _scope(owner, await add_sandbox())
    second = _scope(owner, await add_sandbox())
    first_ids = first.user_id, first.org_id, first.conversation_id
    second_ids = second.user_id, second.org_id, second.conversation_id
    assert await automation_attempt.authorize_attempt(*first_ids)
    assert await automation_attempt.authorize_attempt(*second_ids)
    lease, _ = await GitLabRelayLeaseStore.mint(
        first, 'first-pod', timedelta(minutes=1), automation_attempt=True
    )
    other_lease, _ = await GitLabRelayLeaseStore.mint(
        second, 'second-pod', timedelta(minutes=1), automation_attempt=True
    )

    await automation_attempt.retire_attempt(*first_ids)
    await automation_attempt.retire_attempt(*first_ids)

    assert await GitLabRelayLeaseStore.get_active(lease) is None
    assert await GitLabRelayLeaseStore.get_active(other_lease) is not None
    with pytest.raises(automation_attempt.AutomationAuthorizationRetired):
        await automation_attempt.authorize_attempt(*first_ids)
    with pytest.raises(automation_attempt.AutomationAuthorizationRetired):
        await GitLabRelayLeaseStore.mint(
            first, 'replacement-pod', timedelta(minutes=1), automation_attempt=True
        )


async def test_retirement_before_launch_prevents_late_authorization(
    async_session_maker, owner, monkeypatch
):
    from server.gitlab_relay import automation_attempt

    monkeypatch.setattr(automation_attempt, 'a_session_maker', async_session_maker)
    ids = owner.id, owner.current_org_id, uuid.uuid4()
    await automation_attempt.retire_attempt(*ids)
    with pytest.raises(automation_attempt.AutomationAuthorizationRetired):
        await automation_attempt.authorize_attempt(*ids)


async def test_explicit_retirement_is_independent_of_replica_clocks(
    async_session_maker, owner, monkeypatch
):
    from server.gitlab_relay import automation_attempt

    class ReplicaClock(datetime):
        current = datetime(2026, 12, 10, 12, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return (
                cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)
            )

    monkeypatch.setattr(automation_attempt, 'a_session_maker', async_session_maker)
    monkeypatch.setattr(automation_attempt, 'datetime', ReplicaClock)
    ids = owner.id, owner.current_org_id, uuid.uuid4()
    await automation_attempt.authorize_attempt(*ids)
    await automation_attempt.retire_attempt(*ids)

    ReplicaClock.current -= timedelta(seconds=30)
    with pytest.raises(automation_attempt.AutomationAuthorizationRetired):
        await automation_attempt.authorize_attempt(*ids)
    async with async_session_maker() as session, session.begin():
        with pytest.raises(automation_attempt.AutomationAuthorizationRetired):
            await automation_attempt.require_active_attempt(session, *ids)


async def test_simultaneous_mint_and_retirement_leaves_no_active_lease(
    async_session_maker, add_sandbox, owner, monkeypatch
):
    import asyncio

    from server.gitlab_relay import automation_attempt

    monkeypatch.setattr(automation_attempt, 'a_session_maker', async_session_maker)
    scope = _scope(owner, await add_sandbox())
    ids = scope.user_id, scope.org_id, scope.conversation_id
    await automation_attempt.authorize_attempt(*ids)

    issuance, retired = await asyncio.gather(
        GitLabRelayLeaseStore.mint(
            scope, 'synthetic-pod', timedelta(minutes=1), automation_attempt=True
        ),
        automation_attempt.retire_attempt(*ids),
        return_exceptions=True,
    )

    assert retired is None
    if isinstance(issuance, tuple):
        assert await GitLabRelayLeaseStore.get_active(issuance[0]) is None
    else:
        assert isinstance(issuance, automation_attempt.AutomationAuthorizationRetired)
    with pytest.raises(automation_attempt.AutomationAuthorizationRetired):
        await automation_attempt.authorize_attempt(*ids)


async def test_brokered_allocation_reclaims_after_start_finishes(
    async_session_maker, owner, monkeypatch
):
    from unittest.mock import AsyncMock

    from server.gitlab_relay import automation_attempt, brokered_allocation

    monkeypatch.setattr(automation_attempt, 'a_session_maker', async_session_maker)
    monkeypatch.setattr(brokered_allocation, 'a_session_maker', async_session_maker)
    runtime_delete = AsyncMock(side_effect=[RuntimeError('fixture retry'), None])
    monkeypatch.setattr(brokered_allocation, '_delete_bound_sandbox', runtime_delete)
    run_id = uuid.uuid4()
    user_id, org_id = owner.id, owner.current_org_id
    assert await automation_attempt.authorize_attempt(user_id, org_id, run_id)
    identity = run_id, user_id, org_id
    sandbox_id = await brokered_allocation.begin_brokered_allocation(*identity)
    async with async_session_maker() as session:
        await brokered_allocation.mark_brokered_runtime_dispatch(
            session, *identity, sandbox_id
        )

    with pytest.raises(brokered_allocation.BrokeredAllocationRefused):
        await brokered_allocation.begin_brokered_allocation(*identity)
    with pytest.raises(brokered_allocation.BrokeredReclaimPending):
        await brokered_allocation.reclaim_brokered_allocation(*identity)
    runtime_delete.assert_not_called()

    assert not await brokered_allocation.finish_brokered_allocation(
        *identity, started=True
    )
    with pytest.raises(RuntimeError, match='fixture retry'):
        await brokered_allocation.reclaim_brokered_allocation(*identity)
    await brokered_allocation.reclaim_brokered_allocation(*identity)
    await brokered_allocation.reclaim_brokered_allocation(*identity)

    assert runtime_delete.await_count == 2
    assert runtime_delete.await_args.args == (sandbox_id, user_id, org_id)
    assert runtime_delete.await_args.kwargs['require_presence'] is False


async def test_reclaim_before_start_prevents_late_sandbox_reservation(
    async_session_maker, owner, monkeypatch
):
    from server.gitlab_relay import automation_attempt, brokered_allocation

    monkeypatch.setattr(automation_attempt, 'a_session_maker', async_session_maker)
    monkeypatch.setattr(brokered_allocation, 'a_session_maker', async_session_maker)
    run_id = uuid.uuid4()
    user_id, org_id = owner.id, owner.current_org_id
    identity = run_id, user_id, org_id
    await brokered_allocation.reclaim_brokered_allocation(*identity)
    assert await automation_attempt.authorize_attempt(user_id, org_id, run_id)
    with pytest.raises(brokered_allocation.BrokeredAllocationRefused):
        await brokered_allocation.begin_brokered_allocation(*identity)


async def test_uncertain_runtime_is_still_pending_after_an_absent_lookup(
    async_session_maker, owner, monkeypatch
):
    from unittest.mock import AsyncMock

    from server.gitlab_relay import automation_attempt, brokered_allocation

    monkeypatch.setattr(automation_attempt, 'a_session_maker', async_session_maker)
    monkeypatch.setattr(brokered_allocation, 'a_session_maker', async_session_maker)
    runtime_delete = AsyncMock(
        side_effect=[brokered_allocation.BrokeredReclaimPending(), None]
    )
    monkeypatch.setattr(brokered_allocation, '_delete_bound_sandbox', runtime_delete)
    run_id = uuid.uuid4()
    user_id, org_id = owner.id, owner.current_org_id
    identity = run_id, user_id, org_id
    assert await automation_attempt.authorize_attempt(user_id, org_id, run_id)
    sandbox_id = await brokered_allocation.begin_brokered_allocation(*identity)
    async with async_session_maker() as session:
        await brokered_allocation.mark_brokered_runtime_dispatch(
            session, *identity, sandbox_id
        )
    assert not await brokered_allocation.finish_brokered_allocation(
        *identity, started=False
    )
    with pytest.raises(brokered_allocation.BrokeredReclaimPending):
        await brokered_allocation.reclaim_brokered_allocation(*identity)
    await brokered_allocation.reclaim_brokered_allocation(*identity)
    assert runtime_delete.await_count == 2
    assert all(
        call.kwargs['require_presence'] for call in runtime_delete.await_args_list
    )


async def test_reclaimed_reservation_refuses_dispatch_and_releases_owner_lock(
    async_session_maker, owner, monkeypatch
):
    from server.gitlab_relay import automation_attempt, brokered_allocation

    monkeypatch.setattr(automation_attempt, 'a_session_maker', async_session_maker)
    monkeypatch.setattr(brokered_allocation, 'a_session_maker', async_session_maker)
    run_id = uuid.uuid4()
    user_id, org_id = owner.id, owner.current_org_id
    identity = run_id, user_id, org_id
    await automation_attempt.authorize_attempt(user_id, org_id, run_id)
    sandbox_id = await brokered_allocation.begin_brokered_allocation(*identity)
    await brokered_allocation.reclaim_brokered_allocation(*identity)

    async with async_session_maker() as session:
        with pytest.raises(brokered_allocation.BrokeredAllocationRefused):
            await brokered_allocation.mark_brokered_runtime_dispatch(
                session, *identity, sandbox_id
            )
        assert not session.in_transaction()
        assert not await brokered_allocation.finish_brokered_allocation(
            *identity, started=False
        )


async def test_reclaimer_checks_runtime_before_confirming_an_ambiguous_stop(
    owner, monkeypatch
):
    from unittest.mock import AsyncMock, MagicMock

    import httpx

    from openhands.app_server.sandbox.sandbox_store import REMOTE_BACKEND
    from server.gitlab_relay import brokered_allocation, runtime_identity

    sandbox_id = 'synthetic-sandbox'
    user_id, org_id = owner.id, owner.current_org_id
    service = MagicMock()
    service.db_session.get = AsyncMock(
        return_value=StoredSandbox(
            id=sandbox_id,
            backend=REMOTE_BACKEND,
            created_by_user_id=str(user_id),
            credential_org_id=org_id,
            gitlab_access=SandboxGitLabAccess.BROKERED.value,
        )
    )
    service.db_session.commit = AsyncMock()
    service.delete_sandbox = AsyncMock(return_value=False)
    absent = httpx.HTTPStatusError(
        'fixture absence',
        request=httpx.Request('GET', 'https://runtime.example.test/'),
        response=httpx.Response(404),
    )
    service.confirm_brokered_runtime_exists = AsyncMock(
        side_effect=[absent, None, None]
    )

    async def use_fixture(callback):
        return await callback(service)

    monkeypatch.setattr(runtime_identity, '_with_remote_sandbox_service', use_fixture)
    seen = AsyncMock()
    for _ in range(2):
        with pytest.raises(brokered_allocation.BrokeredReclaimPending):
            await brokered_allocation._delete_bound_sandbox(
                sandbox_id, user_id, org_id, require_presence=True, mark_seen=seen
            )
    seen.assert_awaited_once()
    service.delete_sandbox.assert_awaited_once_with(sandbox_id)
    service.db_session.commit.assert_not_called()


async def test_revoke_by_row_id_keeps_a_replacement_grant_active(owner, add_sandbox):
    sandbox_id = await add_sandbox()
    scope = _scope(owner, sandbox_id)
    _, first = await GitLabRelayLeaseStore.mint(scope, 'pod-1', timedelta(minutes=5))
    _, replacement = await GitLabRelayLeaseStore.mint(
        scope, 'pod-1', timedelta(minutes=5)
    )

    assert await GitLabRelayLeaseStore.revoke(first.id) == 0
    current = await GitLabRelayLeaseStore.get_latest_for_sandbox(sandbox_id)
    assert current.id == replacement.id
    assert current.revoked_at is None
    assert await GitLabRelayLeaseStore.revoke(replacement.id) == 1
    assert await GitLabRelayLeaseStore.revoke(replacement.id) == 0


async def test_mint_retires_its_row_if_refresh_fails_after_commit(
    owner, add_sandbox, monkeypatch
):
    sandbox_id = await add_sandbox()
    failure = RuntimeError('synthetic refresh failure')

    async def fail_refresh(session, instance):
        assert isinstance(instance, GitLabRelayLease)
        raise failure

    monkeypatch.setattr(AsyncSession, 'refresh', fail_refresh)
    with pytest.raises(RuntimeError) as caught:
        await GitLabRelayLeaseStore.mint(
            _scope(owner, sandbox_id), 'pod-1', timedelta(minutes=5)
        )

    assert caught.value is failure
    row = await GitLabRelayLeaseStore.get_latest_for_sandbox(sandbox_id)
    assert row.revoked_at is not None
