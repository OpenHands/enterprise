"""Server-side GitLab grant policy (OHE-4328), against PostgreSQL rows."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from openhands.app_server.sandbox.sandbox_store import (
    SandboxGitLabAccess,
    StoredSandbox,
)
from server.gitlab_relay import policy


@pytest.fixture(autouse=True)
def database(async_session_maker, monkeypatch):
    monkeypatch.setattr(
        'storage.gitlab_relay_lease_store.a_session_maker', async_session_maker
    )


@pytest.fixture
def beta_on(monkeypatch):
    monkeypatch.setenv('GITLAB_RELAY_ENABLED', 'true')
    monkeypatch.delenv('GITLAB_RELAY_ENFORCED_ORG_IDS', raising=False)


@pytest.fixture
def no_enforced_membership():
    with patch.object(policy, '_user_in_enforced_org', new=AsyncMock(return_value=False)):
        yield


@pytest.fixture
def owner(create_user):
    return create_user()


@pytest.fixture
def add_sandbox(async_session_maker, owner):
    async def _add(access: SandboxGitLabAccess):
        sandbox_id = f'sb-{uuid.uuid4().hex[:8]}'
        async with async_session_maker() as session:
            session.add(
                StoredSandbox(
                    id=sandbox_id,
                    created_by_user_id=str(owner.id),
                    credential_org_id=owner.current_org_id,
                    sandbox_spec_id='spec',
                    gitlab_access=access.value,
                )
            )
            await session.commit()
        return sandbox_id

    return _add


async def test_with_the_beta_off_nothing_is_read_and_everything_is_allowed(
    monkeypatch,
):
    monkeypatch.delenv('GITLAB_RELAY_ENABLED', raising=False)
    with patch(
        'storage.gitlab_relay_lease_store.GitLabRelayLeaseStore.get_sandbox_record',
        new=AsyncMock(side_effect=AssertionError('read')),
    ):
        assert await policy.gitlab_grant_allowed('u', sandbox_id='sb')
        assert await policy.gitlab_grant_allowed('u', sandbox_id=None)
        assert not await policy.gitlab_suppressed_for_sandbox('sb')
        assert not await policy.is_gitlab_oauth_provider(1)


async def test_a_grant_for_a_direct_sandbox_of_its_user_is_honored(
    beta_on, owner, add_sandbox
):
    sandbox_id = await add_sandbox(SandboxGitLabAccess.DIRECT)

    assert await policy.gitlab_grant_allowed(str(owner.id), sandbox_id=sandbox_id)
    assert not await policy.gitlab_suppressed_for_sandbox(sandbox_id)


async def test_a_grant_for_a_brokered_sandbox_is_refused(beta_on, owner, add_sandbox):
    sandbox_id = await add_sandbox(SandboxGitLabAccess.BROKERED)

    assert not await policy.gitlab_grant_allowed(str(owner.id), sandbox_id=sandbox_id)
    assert await policy.gitlab_suppressed_for_sandbox(sandbox_id)


async def test_a_grant_naming_another_users_or_a_missing_sandbox_is_refused(
    beta_on, owner, add_sandbox, create_user
):
    sandbox_id = await add_sandbox(SandboxGitLabAccess.DIRECT)
    other = create_user()

    assert not await policy.gitlab_grant_allowed(str(other.id), sandbox_id=sandbox_id)
    assert not await policy.gitlab_grant_allowed(str(owner.id), sandbox_id='gone')
    assert await policy.gitlab_suppressed_for_sandbox('gone')


async def test_a_broker_only_org_refuses_its_direct_sandboxes(
    beta_on, monkeypatch, owner, add_sandbox
):
    sandbox_id = await add_sandbox(SandboxGitLabAccess.DIRECT)
    monkeypatch.setenv('GITLAB_RELAY_ENFORCED_ORG_IDS', str(owner.current_org_id))

    assert not await policy.gitlab_grant_allowed(str(owner.id), sandbox_id=sandbox_id)
    assert await policy.gitlab_suppressed_for_sandbox(sandbox_id)
    assert not await policy.gitlab_grant_allowed(
        str(owner.id), sandbox_id=None, org_id=owner.current_org_id
    )


async def test_a_legacy_grant_is_refused_once_its_user_has_a_brokered_sandbox(
    beta_on, no_enforced_membership, owner, add_sandbox
):
    await add_sandbox(SandboxGitLabAccess.DIRECT)
    assert await policy.gitlab_grant_allowed(str(owner.id), sandbox_id=None)

    await add_sandbox(SandboxGitLabAccess.BROKERED)

    assert not await policy.gitlab_grant_allowed(str(owner.id), sandbox_id=None)


async def test_a_legacy_grant_is_refused_for_a_member_of_a_broker_only_org(
    beta_on, monkeypatch, owner
):
    enforced = uuid.uuid4()
    monkeypatch.setenv('GITLAB_RELAY_ENFORCED_ORG_IDS', str(enforced))
    with patch(
        'storage.org_member_store.OrgMemberStore.get_user_orgs',
        new=AsyncMock(return_value=[SimpleNamespace(org_id=enforced)]),
    ):
        assert not await policy.gitlab_grant_allowed(str(owner.id), sandbox_id=None)


async def test_lookup_failures_refuse(beta_on):
    with patch(
        'storage.gitlab_relay_lease_store.GitLabRelayLeaseStore.get_sandbox_record',
        new=AsyncMock(side_effect=RuntimeError('db down')),
    ):
        assert not await policy.gitlab_grant_allowed('u', sandbox_id='sb')
        assert await policy.gitlab_suppressed_for_sandbox('sb')
    with patch(
        'storage.gitlab_relay_lease_store.GitLabRelayLeaseStore.user_has_brokered_sandbox',
        new=AsyncMock(side_effect=RuntimeError('db down')),
    ):
        assert not await policy.gitlab_grant_allowed('u', sandbox_id=None)


async def test_an_unreadable_oauth_provider_counts_as_gitlab(beta_on):
    with patch(
        'storage.auth_provider_store.AuthProviderStore.get_by_id',
        new=AsyncMock(side_effect=RuntimeError('db down')),
    ):
        assert await policy.is_gitlab_oauth_provider(7)


async def test_scoping_a_context_that_cannot_withhold_fails_closed(
    beta_on, owner, add_sandbox
):
    sandbox_id = await add_sandbox(SandboxGitLabAccess.BROKERED)

    with pytest.raises(policy.GitLabCredentialScopeError):
        await policy.scope_user_context_to_sandbox(object(), sandbox_id)


async def test_scoping_marks_a_brokered_sandbox_suppressed(beta_on, owner, add_sandbox):
    sandbox_id = await add_sandbox(SandboxGitLabAccess.BROKERED)
    calls = []
    context = SimpleNamespace(
        scope_gitlab_credentials=lambda sid, suppressed: calls.append(
            (sid, suppressed)
        )
    )

    await policy.scope_user_context_to_sandbox(context, sandbox_id)

    assert calls == [(sandbox_id, True)]
