"""Server-side GitLab grant policy (OHE-4328), against PostgreSQL rows."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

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
    with patch.object(
        policy, '_user_in_enforced_org', new=AsyncMock(return_value=False)
    ):
        yield


@pytest.fixture
def owner(create_user):
    return create_user()


@pytest.fixture
def beta_off(monkeypatch):
    """The deployment kill switch: ``GITLAB_RELAY_ENABLED`` unset."""
    monkeypatch.delenv('GITLAB_RELAY_ENABLED', raising=False)
    monkeypatch.delenv('GITLAB_RELAY_ENFORCED_ORG_IDS', raising=False)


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


async def test_with_the_beta_off_a_never_brokered_user_keeps_direct_gitlab(
    beta_off, owner, add_sandbox
):
    """The kill switch leaves ordinary direct launches as they were."""
    sandbox_id = await add_sandbox(SandboxGitLabAccess.DIRECT)

    assert await policy.gitlab_grant_allowed(str(owner.id), sandbox_id=sandbox_id)
    assert await policy.gitlab_grant_allowed(str(owner.id), sandbox_id=None)
    assert await policy.gitlab_grant_allowed(
        str(owner.id), sandbox_id=None, org_id=owner.current_org_id
    )
    assert not await policy.gitlab_suppressed_for_sandbox(sandbox_id)
    # A sandbox without a row (another backend) was never brokered.
    assert await policy.gitlab_grant_allowed(str(owner.id), sandbox_id='no-row')
    assert not await policy.gitlab_suppressed_for_sandbox('no-row')
    assert not await policy.gitlab_suppressed_for_sandbox(None)


async def test_with_the_beta_off_a_brokered_sandbox_never_turns_direct(
    beta_off, owner, add_sandbox
):
    """Rollback: the persisted access mode outlives the deployment switch."""
    brokered = await add_sandbox(SandboxGitLabAccess.BROKERED)
    direct = await add_sandbox(SandboxGitLabAccess.DIRECT)

    # Token export and context suppression.
    assert await policy.gitlab_suppressed_for_sandbox(brokered)
    calls = []
    context = SimpleNamespace(
        scope_gitlab_credentials=lambda sid, suppressed: calls.append((sid, suppressed))
    )
    await policy.scope_user_context_to_sandbox(context, brokered)
    await policy.scope_user_context_to_sandbox(context, direct)
    assert calls == [(brokered, True), (direct, False)]
    with pytest.raises(policy.GitLabCredentialScopeError):
        await policy.scope_user_context_to_sandbox(object(), brokered)

    # Grant exchange: a grant naming the brokered sandbox, and a legacy or
    # org-bound grant of its user (provider-type and named OAuth references
    # reach the same decision).
    assert not await policy.gitlab_grant_allowed(str(owner.id), sandbox_id=brokered)
    assert not await policy.gitlab_grant_allowed(str(owner.id), sandbox_id=None)
    assert not await policy.gitlab_grant_allowed(
        str(owner.id), sandbox_id=None, org_id=owner.current_org_id
    )
    # The user's direct sandbox keeps its own grants.
    assert await policy.gitlab_grant_allowed(str(owner.id), sandbox_id=direct)


async def test_with_the_beta_off_a_grant_for_another_users_direct_sandbox_is_refused(
    beta_off, add_sandbox, create_user
):
    sandbox_id = await add_sandbox(SandboxGitLabAccess.DIRECT)
    other = create_user()

    assert not await policy.gitlab_grant_allowed(str(other.id), sandbox_id=sandbox_id)


async def test_with_the_beta_off_lookup_failures_still_refuse(beta_off):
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


async def test_with_the_beta_off_named_oauth_providers_are_still_classified(
    beta_off,
):
    """The named OAuth path keeps recognizing GitLab rows with the switch off."""
    from openhands.app_server.integrations.service_types import ProviderType
    from storage.auth_provider_details import OAuthProviderDetails

    gitlab_details = Mock(spec=OAuthProviderDetails)
    gitlab_details.provider_type = ProviderType.GITLAB
    jira_details = Mock(spec=OAuthProviderDetails)
    jira_details.provider_type = 'jira'
    rows = {
        1: SimpleNamespace(details=gitlab_details),
        2: SimpleNamespace(details=jira_details),
    }
    with patch(
        'storage.auth_provider_store.AuthProviderStore.get_by_id',
        new=AsyncMock(side_effect=lambda provider_id: rows.get(provider_id)),
    ):
        assert await policy.is_gitlab_oauth_provider(1)
        assert not await policy.is_gitlab_oauth_provider(2)
        assert not await policy.is_gitlab_oauth_provider(3)
    with patch(
        'storage.auth_provider_store.AuthProviderStore.get_by_id',
        new=AsyncMock(side_effect=RuntimeError('db down')),
    ):
        assert await policy.is_gitlab_oauth_provider(7)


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
        scope_gitlab_credentials=lambda sid, suppressed: calls.append((sid, suppressed))
    )

    await policy.scope_user_context_to_sandbox(context, sandbox_id)

    assert calls == [(sandbox_id, True)]


# --- org-bound references without a sandbox claim ----------------------------


async def test_an_org_bound_reference_is_judged_by_its_own_org_only(
    beta_on, monkeypatch, owner, add_sandbox
):
    """A brokered sandbox in one org restricts org-scoped references (a custom
    ``GITLAB_TOKEN`` of the org) signed for that org, not those signed for an
    unaffected org of the same user."""
    restricted = owner.current_org_id
    unaffected = uuid.uuid4()
    await add_sandbox(SandboxGitLabAccess.BROKERED, credential_org_id=restricted)
    # A broker-only org elsewhere: unrelated to either reference.
    monkeypatch.setenv('GITLAB_RELAY_ENFORCED_ORG_IDS', str(uuid.uuid4()))

    with patch.object(
        policy,
        '_user_in_enforced_org',
        new=AsyncMock(side_effect=AssertionError('other memberships read')),
    ):
        assert await policy.gitlab_grant_allowed(
            str(owner.id),
            sandbox_id=None,
            org_id=unaffected,
            scope=policy.GitLabGrantScope.ORG,
        )
        assert not await policy.gitlab_grant_allowed(
            str(owner.id),
            sandbox_id=None,
            org_id=restricted,
            scope=policy.GitLabGrantScope.ORG,
        )
    # A legacy reference names no org: any brokered sandbox still refuses it.
    assert not await policy.gitlab_grant_allowed(str(owner.id), sandbox_id=None)


async def test_an_org_bound_reference_is_refused_for_a_broker_only_org(
    beta_on, monkeypatch, owner
):
    enforced = uuid.uuid4()
    monkeypatch.setenv('GITLAB_RELAY_ENFORCED_ORG_IDS', str(enforced))

    for scope in policy.GitLabGrantScope:
        assert not await policy.gitlab_grant_allowed(
            str(owner.id), sandbox_id=None, org_id=enforced, scope=scope
        )
    assert await policy.gitlab_grant_allowed(
        str(owner.id),
        sandbox_id=None,
        org_id=uuid.uuid4(),
        scope=policy.GitLabGrantScope.ORG,
    )


async def test_org_bound_references_follow_brokered_sandboxes_with_the_beta_off(
    beta_off, owner, add_sandbox
):
    restricted = owner.current_org_id
    await add_sandbox(SandboxGitLabAccess.BROKERED, credential_org_id=restricted)

    assert not await policy.gitlab_grant_allowed(
        str(owner.id),
        sandbox_id=None,
        org_id=restricted,
        scope=policy.GitLabGrantScope.ORG,
    )
    assert await policy.gitlab_grant_allowed(
        str(owner.id),
        sandbox_id=None,
        org_id=uuid.uuid4(),
        scope=policy.GitLabGrantScope.ORG,
    )


async def test_an_org_bound_reference_fails_closed_without_db_state(beta_on):
    with patch(
        'storage.gitlab_relay_lease_store.GitLabRelayLeaseStore.user_has_brokered_sandbox',
        new=AsyncMock(side_effect=RuntimeError('db down')),
    ):
        for scope in policy.GitLabGrantScope:
            assert not await policy.gitlab_grant_allowed(
                'u', sandbox_id=None, org_id=uuid.uuid4(), scope=scope
            )


async def test_an_org_bound_reference_keeps_its_sandbox_claim_checks(
    beta_on, owner, add_sandbox, create_user
):
    sandbox_id = await add_sandbox(SandboxGitLabAccess.DIRECT)
    other = create_user()

    assert await policy.gitlab_grant_allowed(
        str(owner.id), sandbox_id=sandbox_id, org_id=owner.current_org_id
    )
    assert not await policy.gitlab_grant_allowed(
        str(other.id), sandbox_id=sandbox_id, org_id=owner.current_org_id
    )


# --- GitHub App broker mode row ----------------------------------------------


class _GitHubScopedContext:
    def __init__(self, *, service_account: bool):
        self.user_auth = SimpleNamespace(is_service_account=lambda: service_account)
        self.gitlab_scopes: list[tuple[str, bool]] = []
        self.github_suppressed = 0

    def scope_gitlab_credentials(self, sandbox_id: str, suppressed: bool) -> None:
        self.gitlab_scopes.append((sandbox_id, suppressed))

    def suppress_github_broker_credentials(self) -> None:
        self.github_suppressed += 1


@pytest.mark.parametrize('service_account', [False, True], ids=['human', 'service'])
async def test_a_direct_sandbox_keeps_github_credentials(
    beta_off, add_sandbox, service_account
):
    sandbox_id = await add_sandbox(SandboxGitLabAccess.DIRECT)
    context = _GitHubScopedContext(service_account=service_account)

    await policy.scope_user_context_to_sandbox(context, sandbox_id)

    assert context.gitlab_scopes == [(sandbox_id, False)]
    assert context.github_suppressed == 0
    assert (
        await policy.withheld_sandbox_secret_names(
            sandbox_id, {'SAVED_FOR_JOB'}, require_record=True
        )
        == set()
    )


@pytest.mark.parametrize('service_account', [False, True], ids=['human', 'service'])
async def test_a_brokered_github_sandbox_withholds_github_credentials(
    beta_off, add_sandbox, service_account
):
    sandbox_id = await add_sandbox(SandboxGitLabAccess.BROKERED_GITHUB)
    context = _GitHubScopedContext(service_account=service_account)

    await policy.scope_user_context_to_sandbox(context, sandbox_id)

    assert context.github_suppressed == 1
    with pytest.raises(policy.GitLabCredentialScopeError):
        await policy.scope_user_context_to_sandbox(
            SimpleNamespace(scope_gitlab_credentials=lambda *_: None), sandbox_id
        )


async def test_a_missing_mode_row_is_direct_for_a_person_only(beta_off):
    """Rowless sandboxes come from the process backend, which writes no row.

    Remote and managed backends add the row before their runtime starts, so
    only a service account (Automation) reaching a rowless sandbox is withheld.
    """
    person = _GitHubScopedContext(service_account=False)
    await policy.scope_user_context_to_sandbox(person, 'no-row')
    assert person.github_suppressed == 0

    service = _GitHubScopedContext(service_account=True)
    await policy.scope_user_context_to_sandbox(service, 'no-row')
    assert service.github_suppressed == 1

    assert await policy.withheld_sandbox_secret_names('no-row', {'A'}) == set()
    assert await policy.withheld_sandbox_secret_names(
        'no-row', {'A'}, require_record=True
    ) == {'A'}


async def test_an_unreadable_mode_row_withholds_github_credentials(beta_off):
    _GitHubScopedContext(service_account=False)
    with patch(
        'storage.gitlab_relay_lease_store.GitLabRelayLeaseStore.get_sandbox_record',
        new=AsyncMock(side_effect=RuntimeError('db down')),
    ):
        assert await policy.github_suppressed_for_sandbox('any')
        assert await policy.withheld_sandbox_secret_names('any', {'A'}) == {'A'}
