"""An interactive member's brokered GitHub.com lease, on PostgreSQL: what it
binds, and that revocation, a new lease, deleting the sandbox and removing
the GitHub App provider all retire it.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import SecretStr
from sqlalchemy import delete

from openhands.app_server.integrations.service_types import ProviderType
from openhands.app_server.sandbox.sandbox_store import (
    SandboxGitLabAccess,
    StoredSandbox,
)
from storage.auth_provider import AuthProvider
from storage.auth_provider_details import OAuthProviderDetails
from storage.gitlab_relay_lease_store import GitLabRelayLeaseStore, LeaseScope

LINK_VERSION = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def database(async_session_maker, oauth_v2_stores, monkeypatch):
    monkeypatch.setattr(
        'storage.gitlab_relay_lease_store.a_session_maker', async_session_maker
    )


@pytest.fixture
def owner(create_user):
    return create_user()


@pytest.fixture
async def github_app_provider(async_session_maker):
    provider = AuthProvider(
        title='Synthetic GitHub App',
        is_idp=False,
        details=OAuthProviderDetails(
            provider_type=ProviderType.GITHUB,
            client_id='Iv23synthetic0client',
            client_secret=SecretStr('synthetic-client-secret'),
            authorization_url='https://github.com/login/oauth/authorize',
            token_url='https://github.com/login/oauth/access_token',
        ),
    )
    async with async_session_maker() as session:
        session.add(provider)
        await session.commit()
        await session.refresh(provider)
    return provider


@pytest.fixture
async def sandbox_id(async_session_maker, owner):
    row = StoredSandbox(
        id=f'sb-{uuid.uuid4().hex[:8]}',
        created_by_user_id=str(owner.id),
        credential_org_id=owner.current_org_id,
        sandbox_spec_id='spec',
        gitlab_access=SandboxGitLabAccess.BROKERED_GITHUB.value,
    )
    async with async_session_maker() as session:
        session.add(row)
        await session.commit()
    return row.id


def _scope(owner, sandbox_id, provider, access='read_write'):
    return LeaseScope(
        user_id=owner.id,
        org_id=owner.current_org_id,
        conversation_id=uuid.uuid4(),
        sandbox_id=sandbox_id,
        git_provider_id=provider.id,
        gitlab_host='github.com',
        project_id=880088,
        project_path='synthetic-org/private-repo',
        access=access,
        provider='github_user',
        github_app_id=424242,
        github_installation_id=5150,
        github_connection_version=LINK_VERSION,
    )


async def _mint(scope):
    return await GitLabRelayLeaseStore.mint(
        scope, pod_uid='pod-uid-1', ttl=timedelta(hours=1)
    )


async def test_the_lease_binds_the_member_link_app_and_repository(
    owner, sandbox_id, github_app_provider
):
    lease, row = await _mint(_scope(owner, sandbox_id, github_app_provider))

    active = await GitLabRelayLeaseStore.get_active(lease)
    assert active is not None and active.id == row.id
    assert active.provider == 'github_user'
    assert active.user_id == owner.id
    assert active.org_id == owner.current_org_id
    assert active.git_provider_id == github_app_provider.id
    assert active.gitlab_host == 'github.com'
    assert (active.project_id, active.project_path) == (
        880088,
        'synthetic-org/private-repo',
    )
    assert (active.github_app_id, active.github_installation_id) == (424242, 5150)
    assert active.github_connection_version == LINK_VERSION
    # Only its digest is stored.
    assert lease not in repr(active.__dict__)


async def test_revocation_retires_the_lease(owner, sandbox_id, github_app_provider):
    lease, _ = await _mint(_scope(owner, sandbox_id, github_app_provider))

    assert await GitLabRelayLeaseStore.revoke_for_sandbox(sandbox_id) == 1
    assert await GitLabRelayLeaseStore.get_active(lease) is None


async def test_a_new_lease_retires_the_previous_one(
    owner, sandbox_id, github_app_provider
):
    first, _ = await _mint(_scope(owner, sandbox_id, github_app_provider))
    second, _ = await _mint(_scope(owner, sandbox_id, github_app_provider, 'read'))

    assert await GitLabRelayLeaseStore.get_active(first) is None
    assert (await GitLabRelayLeaseStore.get_active(second)).access == 'read'


async def test_deleting_the_sandbox_retires_the_lease(
    async_session_maker, owner, sandbox_id, github_app_provider
):
    lease, _ = await _mint(_scope(owner, sandbox_id, github_app_provider))

    async with async_session_maker() as session:
        await session.execute(
            delete(StoredSandbox).where(StoredSandbox.id == sandbox_id)
        )
        await session.commit()

    assert await GitLabRelayLeaseStore.get_active(lease) is None


async def test_removing_the_github_app_provider_retires_the_lease(
    async_session_maker, owner, sandbox_id, github_app_provider
):
    lease, _ = await _mint(_scope(owner, sandbox_id, github_app_provider))

    async with async_session_maker() as session:
        await session.execute(
            delete(AuthProvider).where(AuthProvider.id == github_app_provider.id)
        )
        await session.commit()

    assert await GitLabRelayLeaseStore.get_active(lease) is None
