"""GitLab grant scope (OHE-4328): provider tokens are user-bound, custom
``GITLAB_TOKEN`` secrets are org-bound. Against PostgreSQL rows; fake data only.
"""

import uuid
from unittest.mock import AsyncMock, patch

import pytest

from openhands.app_server.sandbox.sandbox_store import (
    SandboxGitLabAccess,
    StoredSandbox,
)
from server.gitlab_relay import policy
from server.gitlab_relay.policy import GitLabGrantScope

USER = GitLabGrantScope.USER
ORG = GitLabGrantScope.ORG


@pytest.fixture(autouse=True)
def database(async_session_maker, monkeypatch):
    monkeypatch.setattr(
        'storage.gitlab_relay_lease_store.a_session_maker', async_session_maker
    )


@pytest.fixture(params=['beta_on', 'beta_off'])
def either_switch(request, monkeypatch):
    """``GITLAB_RELAY_ENABLED`` on, then unset; no broker-only orgs."""
    if request.param == 'beta_on':
        monkeypatch.setenv('GITLAB_RELAY_ENABLED', 'true')
    else:
        monkeypatch.delenv('GITLAB_RELAY_ENABLED', raising=False)
    monkeypatch.delenv('GITLAB_RELAY_ENFORCED_ORG_IDS', raising=False)
    return request.param


@pytest.fixture
def beta_on(monkeypatch):
    monkeypatch.setenv('GITLAB_RELAY_ENABLED', 'true')
    monkeypatch.delenv('GITLAB_RELAY_ENFORCED_ORG_IDS', raising=False)


@pytest.fixture
def no_enforced_membership():
    with patch.object(
        policy, '_user_in_enforced_org', new=AsyncMock(return_value=False)
    ):
        yield


@pytest.fixture
def owner(create_user):
    return create_user()


@pytest.fixture
def add_sandbox(async_session_maker, owner):
    async def _add(access: SandboxGitLabAccess, credential_org_id=None):
        sandbox_id = f'sb-{uuid.uuid4().hex[:8]}'
        async with async_session_maker() as session:
            session.add(
                StoredSandbox(
                    id=sandbox_id,
                    created_by_user_id=str(owner.id),
                    credential_org_id=credential_org_id or owner.current_org_id,
                    sandbox_spec_id='spec',
                    gitlab_access=access.value,
                )
            )
            await session.commit()
        return sandbox_id

    return _add


@pytest.fixture
def add_legacy_brokered_sandbox(async_session_maker, owner):
    """A brokered row written before its credential org was recorded."""

    async def _add():
        sandbox_id = f'sb-legacy-{uuid.uuid4().hex[:8]}'
        async with async_session_maker() as session:
            session.add(
                StoredSandbox(
                    id=sandbox_id,
                    created_by_user_id=str(owner.id),
                    credential_org_id=None,
                    sandbox_spec_id='spec',
                    gitlab_access=SandboxGitLabAccess.BROKERED.value,
                )
            )
            await session.commit()
        return sandbox_id

    return _add


async def test_a_provider_grant_signed_for_another_org_is_still_user_bound(
    either_switch, owner, add_sandbox
):
    """A provider token is the user's, whichever org signed the envelope."""
    restricted = owner.current_org_id
    unaffected = uuid.uuid4()
    await add_sandbox(SandboxGitLabAccess.BROKERED, credential_org_id=restricted)

    for org_id in (unaffected, restricted):
        assert not await policy.gitlab_grant_allowed(
            str(owner.id), sandbox_id=None, org_id=org_id, scope=USER
        )


async def test_a_custom_gitlab_token_stays_scoped_to_its_org(
    either_switch, owner, add_sandbox
):
    restricted = owner.current_org_id
    unaffected = uuid.uuid4()
    await add_sandbox(SandboxGitLabAccess.BROKERED, credential_org_id=restricted)

    with patch.object(
        policy,
        '_user_in_enforced_org',
        new=AsyncMock(side_effect=AssertionError('other memberships read')),
    ):
        assert await policy.gitlab_grant_allowed(
            str(owner.id), sandbox_id=None, org_id=unaffected, scope=ORG
        )
        assert not await policy.gitlab_grant_allowed(
            str(owner.id), sandbox_id=None, org_id=restricted, scope=ORG
        )


async def test_a_legacy_brokered_row_without_an_org_refuses_provider_grants(
    either_switch, owner, add_legacy_brokered_sandbox
):
    await add_legacy_brokered_sandbox()

    assert not await policy.gitlab_grant_allowed(
        str(owner.id), sandbox_id=None, org_id=uuid.uuid4(), scope=USER
    )
    assert not await policy.gitlab_grant_allowed(str(owner.id), sandbox_id=None)


async def test_a_provider_grant_is_allowed_for_a_never_brokered_user(
    either_switch, no_enforced_membership, owner
):
    assert await policy.gitlab_grant_allowed(
        str(owner.id), sandbox_id=None, org_id=uuid.uuid4(), scope=USER
    )
    assert await policy.gitlab_grant_allowed(
        str(owner.id), sandbox_id=None, org_id=uuid.uuid4(), scope=ORG
    )


async def test_a_provider_grant_follows_broker_only_membership_with_the_beta_on(
    beta_on, owner
):
    """Membership of any broker-only org withholds the user's own token; an
    org-scoped custom secret of another org is still judged by that org."""
    with patch.object(
        policy, '_user_in_enforced_org', new=AsyncMock(return_value=True)
    ):
        assert not await policy.gitlab_grant_allowed(
            str(owner.id), sandbox_id=None, org_id=uuid.uuid4(), scope=USER
        )
        assert await policy.gitlab_grant_allowed(
            str(owner.id), sandbox_id=None, org_id=uuid.uuid4(), scope=ORG
        )


async def test_the_scope_defaults_to_user_bound(either_switch, owner, add_sandbox):
    await add_sandbox(
        SandboxGitLabAccess.BROKERED, credential_org_id=owner.current_org_id
    )

    assert not await policy.gitlab_grant_allowed(
        str(owner.id), sandbox_id=None, org_id=uuid.uuid4()
    )


async def test_a_direct_sandbox_claim_is_judged_by_its_sandbox_in_either_scope(
    either_switch, owner, add_sandbox, create_user
):
    """A brokered sandbox elsewhere does not affect a claim for a direct one."""
    direct = await add_sandbox(SandboxGitLabAccess.DIRECT)
    await add_sandbox(SandboxGitLabAccess.BROKERED, credential_org_id=uuid.uuid4())
    other = create_user()

    for scope in GitLabGrantScope:
        assert await policy.gitlab_grant_allowed(
            str(owner.id),
            sandbox_id=direct,
            org_id=owner.current_org_id,
            scope=scope,
        )
        assert not await policy.gitlab_grant_allowed(
            str(other.id),
            sandbox_id=direct,
            org_id=owner.current_org_id,
            scope=scope,
        )
