from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

from storage.jira_dc_integration_store import (
    EMAIL_MATCH_JIRA_DC_USER_ID,
    JiraDcIntegrationStore,
    workspace_available_install_wide,
)
from storage.jira_dc_workspace import JiraDcWorkspace


def _workspace(org_id=None, admin_user_id='admin-1', status='active'):
    workspace = Mock(spec=JiraDcWorkspace)
    workspace.org_id = org_id
    workspace.admin_user_id = admin_user_id
    workspace.status = status
    return workspace


class TestWorkspaceAvailableInstallWide:
    """The one rule behind GET /workspaces/status and the enricher's token
    injection: the install's active connection serves every org; its org_id is
    the owning/admin org, not a visibility boundary."""

    def test_team_org_stamp_is_available_to_everyone(self):
        workspace = _workspace(org_id=uuid4(), admin_user_id='admin-1')
        assert workspace_available_install_wide(workspace) is True

    def test_personal_org_stamp_is_available_to_everyone(self):
        admin_id = uuid4()
        workspace = _workspace(org_id=admin_id, admin_user_id=str(admin_id))
        assert workspace_available_install_wide(workspace) is True

    def test_workspace_without_org_is_available_to_everyone(self):
        assert workspace_available_install_wide(_workspace(org_id=None)) is True

    def test_inactive_workspace_is_not_available(self):
        workspace = _workspace(org_id=uuid4(), status='inactive')
        assert workspace_available_install_wide(workspace) is False


@pytest.fixture
def store(async_session_maker):
    with patch(
        'storage.jira_dc_integration_store.a_session_maker', async_session_maker
    ):
        yield JiraDcIntegrationStore()


async def _link_with_tokens(
    store: JiraDcIntegrationStore,
    keycloak_user_id: str = 'user-1',
    jira_dc_user_id: str = 'JIRAUSER10001',
    workspace_id: int = 1,
) -> None:
    await store.create_workspace_link(
        keycloak_user_id=keycloak_user_id,
        jira_dc_user_id=jira_dc_user_id,
        jira_dc_workspace_id=workspace_id,
    )
    await store.update_user_oauth_tokens(
        keycloak_user_id=keycloak_user_id,
        workspace_id=workspace_id,
        encrypted_access_token='access',
        encrypted_refresh_token='refresh',
        access_token_expires_at=100,
        refresh_token_expires_at=200,
    )


class TestSetJiraDcUserId:
    """Run against the real test database."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize('status', ['active', 'inactive'])
    async def test_replaces_the_placeholder_of_an_email_match_link(self, store, status):
        await store.create_workspace_link(
            keycloak_user_id='user-1',
            jira_dc_user_id=EMAIL_MATCH_JIRA_DC_USER_ID,
            jira_dc_workspace_id=1,
            status=status,
        )

        changed = await store.set_jira_dc_user_id('user-1', 1, 'JIRAUSER10001')

        link = await store.get_user_by_keycloak_id_and_workspace('user-1', 1)
        assert changed == 1
        assert link.jira_dc_user_id == 'JIRAUSER10001'
        assert link.status == status

    @pytest.mark.asyncio
    async def test_drops_the_tokens_issued_to_the_previous_jira_user(self, store):
        await _link_with_tokens(store, jira_dc_user_id='JIRAUSER10001')

        changed = await store.set_jira_dc_user_id('user-1', 1, 'JIRAUSER20002')

        link = await store.get_user_by_keycloak_id_and_workspace('user-1', 1)
        assert changed == 1
        assert link.jira_dc_user_id == 'JIRAUSER20002'
        assert link.oauth_access_token_encrypted is None
        assert link.oauth_refresh_token_encrypted is None
        assert link.oauth_access_token_expires_at is None
        assert link.oauth_refresh_token_expires_at is None

    @pytest.mark.asyncio
    async def test_keeps_the_tokens_when_the_jira_user_is_unchanged(self, store):
        await _link_with_tokens(store, jira_dc_user_id='JIRAUSER10001')

        changed = await store.set_jira_dc_user_id('user-1', 1, 'JIRAUSER10001')

        assert changed == 0
        assert await store.get_user_oauth_tokens(
            keycloak_user_id='user-1', workspace_id=1
        ) == ('access', 'refresh', 100, 200)

    @pytest.mark.asyncio
    async def test_leaves_other_users_and_other_workspaces_alone(self, store):
        await _link_with_tokens(store, keycloak_user_id='user-1', workspace_id=1)
        await _link_with_tokens(store, keycloak_user_id='user-2', workspace_id=1)
        await store.create_workspace_link(
            keycloak_user_id='user-1',
            jira_dc_user_id='JIRAUSER10001',
            jira_dc_workspace_id=2,
            status='inactive',
        )

        changed = await store.set_jira_dc_user_id('user-1', 1, 'JIRAUSER20002')

        assert changed == 1
        other_user = await store.get_user_by_keycloak_id_and_workspace('user-2', 1)
        other_workspace = await store.get_user_by_keycloak_id_and_workspace('user-1', 2)
        assert other_user.jira_dc_user_id == 'JIRAUSER10001'
        assert other_user.oauth_access_token_encrypted == 'access'
        assert other_workspace.jira_dc_user_id == 'JIRAUSER10001'
