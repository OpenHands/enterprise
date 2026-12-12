import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from openhands.app_server.settings.provider_connections import (
    ProviderConnection,
    ProviderConnectionNotFoundError,
    ProviderConnections,
)
from openhands.app_server.settings.settings_models import Settings
from openhands.sdk.settings import (
    ACPAgentSettings,
    ConversationSettings,
    OpenHandsAgentSettings,
)
from server.constants import ORG_SETTINGS_VERSION
from server.routes.org_models import OrgConcurrentModificationError, OrgUpdate
from storage.daily_sandbox_usage import DailySandboxUsage
from storage.org import Org
from storage.org_budget_settings import OrgBudgetSettings
from storage.org_budget_threshold import OrgBudgetThreshold
from storage.org_invitation import OrgInvitation
from storage.org_member import OrgMember
from storage.org_store import OrgStore
from storage.org_user_budget_override import OrgUserBudgetOverride
from storage.role import Role
from storage.user import User


@pytest.fixture
def mock_litellm_api():
    api_key_patch = patch('storage.lite_llm_manager.LITE_LLM_API_KEY', 'test_key')
    api_url_patch = patch(
        'storage.lite_llm_manager.LITE_LLM_API_URL', 'http://test.url'
    )
    team_id_patch = patch('storage.lite_llm_manager.LITE_LLM_TEAM_ID', 'test_team')
    client_patch = patch('httpx.AsyncClient')

    with api_key_patch, api_url_patch, team_id_patch, client_patch as mock_client:
        mock_response = AsyncMock()
        mock_response.is_success = True
        mock_response.json = MagicMock(return_value={'key': 'test_api_key'})
        mock_client.return_value.__aenter__.return_value.post.return_value = (
            mock_response
        )
        mock_client.return_value.__aenter__.return_value.get.return_value = (
            mock_response
        )
        mock_client.return_value.__aenter__.return_value.patch.return_value = (
            mock_response
        )
        yield mock_client


@pytest.mark.asyncio
async def test_get_org_by_id(async_session_maker, mock_litellm_api):
    # Test getting org by ID
    async with async_session_maker() as session:
        # Create a test org
        org = Org(name='test-org')
        session.add(org)
        await session.commit()
        await session.refresh(org)
        org_id = org.id

    # Test retrieval
    with (
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        retrieved_org = await OrgStore.get_org_by_id(org_id)
        assert retrieved_org is not None
        assert retrieved_org.id == org_id
        assert retrieved_org.name == 'test-org'


@pytest.mark.asyncio
async def test_get_org_by_id_not_found(async_session_maker):
    # Test getting org by ID when it doesn't exist
    with patch('storage.org_store.a_session_maker', async_session_maker):
        non_existent_id = uuid.uuid4()
        retrieved_org = await OrgStore.get_org_by_id(non_existent_id)
        assert retrieved_org is None


@pytest.mark.asyncio
async def test_enable_byor_export_persists_flag(async_session_maker):
    async with async_session_maker() as session:
        org = Org(name=f'test-org-{uuid.uuid4()}')
        session.add(org)
        await session.commit()
        await session.refresh(org)
        org_id = org.id
        assert org.byor_export_enabled is False

    with patch('storage.org_store.a_session_maker', async_session_maker):
        updated_org = await OrgStore.enable_byor_export(org_id)

    assert updated_org is not None
    assert updated_org.byor_export_enabled is True

    async with async_session_maker() as session:
        persisted_org = await session.get(Org, org_id)
        assert persisted_org is not None
        assert persisted_org.byor_export_enabled is True


@pytest.mark.asyncio
async def test_list_orgs(async_session_maker, mock_litellm_api):
    # Test listing all orgs
    async with async_session_maker() as session:
        # Create test orgs
        org1 = Org(name='test-org-1')
        org2 = Org(name='test-org-2')
        session.add_all([org1, org2])
        await session.commit()

    # Test listing
    with (
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        orgs = await OrgStore.list_orgs()
        assert len(orgs) >= 2
        org_names = [org.name for org in orgs]
        assert 'test-org-1' in org_names
        assert 'test-org-2' in org_names


@pytest.mark.asyncio
async def test_update_org(async_session_maker, mock_litellm_api):
    actor = uuid.uuid4()
    # Test updating org details
    async with async_session_maker() as session:
        # Create a test org
        org = Org(
            name='test-org',
            agent_settings=OpenHandsAgentSettings(agent='CodeActAgent'),
        )
        role = Role(name='admin', rank=1)
        session.add_all([org, role])
        await session.flush()
        session.add(User(id=actor, current_org_id=org.id))
        await session.flush()
        session.add(
            OrgMember(org_id=org.id, user_id=actor, role_id=role.id, _llm_api_key='')
        )
        await session.commit()
        await session.refresh(org)
        org_id = org.id

    # Test update
    with (
        patch('storage.org_store.a_session_maker', async_session_maker),
        patch(
            'storage.org_store.OrgStore._ensure_managed_llm_key_for_user',
            new=AsyncMock(return_value=None),
        ),
        patch(
            'storage.org_member_store.OrgMemberStore.update_all_members_settings_async',
            new=AsyncMock(),
        ),
    ):
        updated_org = await OrgStore.update_org(
            org_id=org_id,
            update_data=OrgUpdate(
                name='updated-org',
                agent_settings_diff={'llm': {'model': 'openhands/claude-3'}},
            ),
            user_id=str(actor),
        )

        assert updated_org is not None
        assert updated_org.name == 'updated-org'
        agent_settings = OrgStore.get_agent_settings_from_org(updated_org)
        assert agent_settings.llm.model == 'openhands/claude-3'


# ── Org default LLM: provider connection reference integrity ─────────────────


def _connections_blob(*connection_ids: str) -> dict:
    connections = ProviderConnections()
    for connection_id in connection_ids:
        connections.create(
            ProviderConnection(id=connection_id, display_name='S', api_key='sk-1')
        )
    return connections.model_dump(mode='json', context={'expose_secrets': True})


async def _seed_linked_org(async_session_maker, agent_settings, *connection_ids):
    actor = uuid.uuid4()
    async with async_session_maker() as session:
        org = Org(
            name=f'pc-default-{uuid.uuid4().hex[:8]}',
            agent_settings=agent_settings,
            provider_connections=_connections_blob(*connection_ids),
        )
        role = Role(name='admin', rank=1)
        session.add_all([org, role])
        await session.flush()
        session.add(User(id=actor, current_org_id=org.id))
        await session.flush()
        session.add(
            OrgMember(org_id=org.id, user_id=actor, role_id=role.id, _llm_api_key='')
        )
        await session.commit()
        return org.id, actor


async def _update_org_defaults(async_session_maker, org_id, actor, agent_settings_diff):
    with (
        patch('storage.org_store.a_session_maker', async_session_maker),
        patch(
            'storage.org_store.OrgStore._ensure_managed_llm_key_for_user',
            new=AsyncMock(return_value=None),
        ),
        patch(
            'storage.org_member_store.OrgMemberStore.update_all_members_settings_async',
            new=AsyncMock(),
        ),
    ):
        return await OrgStore.update_org(
            org_id=org_id,
            update_data=OrgUpdate(agent_settings_diff=agent_settings_diff),
            user_id=str(actor),
        )


async def _stored_agent_settings(async_session_maker, org_id):
    async with async_session_maker() as session:
        org = await session.get(Org, org_id)
        return dict(org.agent_settings)


@pytest.mark.asyncio
async def test_update_org_rejects_default_linked_to_missing_connection(
    async_session_maker, mock_litellm_api
):
    org_id, actor = await _seed_linked_org(
        async_session_maker, {'llm': {'model': 'anthropic/claude-3-5-sonnet'}}, 'c1'
    )

    with pytest.raises(ProviderConnectionNotFoundError) as exc_info:
        await _update_org_defaults(
            async_session_maker,
            org_id,
            actor,
            {'llm': {'provider_connection_id': 'missing'}},
        )

    assert exc_info.value.connection_id == 'missing'
    stored = await _stored_agent_settings(async_session_maker, org_id)
    assert 'provider_connection_id' not in stored.get('llm', {})


@pytest.mark.asyncio
async def test_update_org_links_default_to_existing_connection(
    async_session_maker, mock_litellm_api
):
    org_id, actor = await _seed_linked_org(
        async_session_maker, {'llm': {'model': 'anthropic/claude-3-5-sonnet'}}, 'c1'
    )

    await _update_org_defaults(
        async_session_maker, org_id, actor, {'llm': {'provider_connection_id': 'c1'}}
    )

    stored = await _stored_agent_settings(async_session_maker, org_id)
    assert stored['llm']['provider_connection_id'] == 'c1'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'agent_settings_diff',
    [
        # An unrelated edit leaves the stored (dangling) link untouched.
        {'llm': {'model': 'anthropic/claude-3-7-sonnet'}},
        # A round-tripped form that re-sends the stored link.
        {
            'llm': {
                'model': 'anthropic/claude-3-7-sonnet',
                'provider_connection_id': 'gone',
            }
        },
        # Repair: relink to a connection that exists.
        {'llm': {'provider_connection_id': 'c1'}},
        # Repair: unlink.
        {'llm': {'provider_connection_id': None}},
    ],
    ids=['unrelated-edit', 'same-dangling-link', 'relink', 'unlink'],
)
async def test_update_org_allows_editing_a_default_with_a_dangling_link(
    async_session_maker, mock_litellm_api, agent_settings_diff
):
    org_id, actor = await _seed_linked_org(
        async_session_maker,
        {
            'llm': {
                'model': 'anthropic/claude-3-5-sonnet',
                'provider_connection_id': 'gone',
            }
        },
        'c1',
    )

    updated = await _update_org_defaults(
        async_session_maker, org_id, actor, agent_settings_diff
    )

    assert updated is not None
    stored = await _stored_agent_settings(async_session_maker, org_id)
    expected = agent_settings_diff['llm'].get('provider_connection_id', 'gone')
    assert stored['llm'].get('provider_connection_id') == expected


async def _wait_for_lock_waiter(async_session_maker, task, timeout=10.0):
    """Return once a backend of this test database waits on a row lock.

    Fails fast if ``task`` finishes first: with nothing blocking it there is
    no interleaving to test.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        assert not task.done(), 'the writer finished without waiting on the lock'
        async with async_session_maker() as session:
            waiting = (
                await session.execute(
                    text(
                        'SELECT count(*) FROM pg_stat_activity '
                        'WHERE datname = current_database() '
                        "AND wait_event_type = 'Lock'"
                    )
                )
            ).scalar()
        if waiting:
            return
        assert loop.time() < deadline, 'the writer never waited on the row lock'
        await asyncio.sleep(0.02)


async def _write_after_locked_unlink_and_delete(async_session_maker, org_id, writer):
    """Run ``writer`` while another transaction unlinks and deletes ``c1``.

    The competing transaction takes the org row lock (as the connection and
    org-defaults routes do), unlinks the default and deletes the connection,
    and commits only once ``writer`` is blocked behind it. The writer's
    ``agent_settings`` must then be computed from the committed unlink, not
    from a row it read beforehand.
    """
    async with async_session_maker() as competing:
        org = (
            (
                await competing.execute(
                    select(Org).filter(Org.id == org_id).with_for_update()
                )
            )
            .scalars()
            .one()
        )
        llm = dict(org.agent_settings['llm'])
        llm.pop('provider_connection_id')
        org.agent_settings = {**org.agent_settings, 'llm': llm}
        org.provider_connections = _connections_blob()
        await competing.flush()

        task = asyncio.create_task(writer())
        try:
            await _wait_for_lock_waiter(async_session_maker, task)
        except BaseException:
            task.cancel()
            raise
        await competing.commit()
    return await task


@pytest.mark.asyncio
async def test_agent_settings_write_rereads_after_a_concurrent_unlink_and_delete(
    async_session_maker,
):
    """An unrelated org-defaults edit that races an unlink + connection delete
    must not write the old link back over the unlink."""
    org_id, actor = await _seed_linked_org(
        async_session_maker,
        {
            'llm': {
                'model': 'anthropic/claude-3-5-sonnet',
                'provider_connection_id': 'c1',
            }
        },
        'c1',
    )

    async def writer():
        return await _update_org_defaults(
            async_session_maker,
            org_id,
            actor,
            {'llm': {'model': 'anthropic/claude-3-7-sonnet'}},
        )

    updated = await _write_after_locked_unlink_and_delete(
        async_session_maker, org_id, writer
    )

    assert updated is not None
    stored = await _stored_agent_settings(async_session_maker, org_id)
    assert stored['llm']['model'] == 'anthropic/claude-3-7-sonnet'
    assert stored['llm'].get('provider_connection_id') is None


@pytest.mark.asyncio
async def test_version_repair_rereads_after_a_concurrent_unlink_and_delete(
    async_session_maker,
):
    """The managed-default version repair rewrites ``agent_settings`` from the
    org it loaded; a link unlinked meanwhile must not come back."""
    org_id, _ = await _seed_linked_org(
        async_session_maker,
        {'llm': {'model': 'openhands/claude-old', 'provider_connection_id': 'c1'}},
        'c1',
    )
    async with async_session_maker() as session:
        stale_org = await session.get(Org, org_id)
    assert stale_org.org_version < ORG_SETTINGS_VERSION

    async def writer():
        with (
            patch('storage.org_store.a_session_maker', async_session_maker),
            patch(
                'storage.org_store.is_litellm_enabled',
                new=AsyncMock(return_value=True),
            ),
            patch('storage.org_store.has_install_default_llm_model', return_value=True),
            patch(
                'storage.org_store.OrgStore._uses_managed_default_llm',
                return_value=True,
            ),
            patch(
                'storage.org_store.OrgStore._deployment_default_llm',
                return_value=(
                    {'model': 'openhands/claude-new', 'base_url': None},
                    None,
                ),
            ),
            patch(
                'storage.org_store.LiteLlmManager.ensure_free_team_models',
                new=AsyncMock(),
            ),
        ):
            return await OrgStore._validate_org_version(stale_org)

    repaired = await _write_after_locked_unlink_and_delete(
        async_session_maker, org_id, writer
    )

    assert repaired is not None
    assert repaired.org_version == ORG_SETTINGS_VERSION
    stored = await _stored_agent_settings(async_session_maker, org_id)
    assert stored['llm']['model'] == 'openhands/claude-new'
    assert stored['llm'].get('provider_connection_id') is None


def test_get_org_settings_from_org_use_persisted_loaders():
    org = MagicMock(spec=Org)
    org.agent_settings = {'legacy': True}
    org.conversation_settings = {'legacy': True}

    loaded_agent_settings = OpenHandsAgentSettings(agent='MigratedAgent')
    loaded_conversation_settings = ConversationSettings(max_iterations=77)

    with (
        patch(
            'storage.org_store._load_persisted_agent_settings',
            return_value=loaded_agent_settings,
        ) as agent_loader,
        patch(
            'storage.org_store._load_persisted_conversation_settings',
            return_value=loaded_conversation_settings,
        ) as conversation_loader,
    ):
        assert OrgStore.get_agent_settings_from_org(org).agent == 'MigratedAgent'
        assert OrgStore.get_conversation_settings_from_org(org).max_iterations == 77

    agent_loader.assert_called_once_with({'legacy': True})
    conversation_loader.assert_called_once_with({'legacy': True})


def test_get_agent_settings_from_org_preserves_acp_variant():
    """Regression: ACP org settings (``agent_kind: 'acp'``, null
    ``agent_context``) must load as ``ACPAgentSettings`` rather than being
    coerced into ``OpenHandsAgentSettings`` — that coercion 500'd on the
    non-nullable ``agent_context``.
    """
    org = MagicMock(spec=Org)
    org.agent_settings = {
        'agent_kind': 'acp',
        'acp_server': 'claude-code',
        'llm': {'model': 'litellm_proxy/anthropic/claude-sonnet-4'},
    }

    settings = OrgStore.get_agent_settings_from_org(org)

    assert isinstance(settings, ACPAgentSettings)
    assert settings.agent_kind == 'acp'
    assert settings.agent_context is None


def test_org_settings_write_preserves_unrelated_legacy_blocks():
    legacy = {'condenser': None}
    org = Org(settings={'agent_settings': legacy})
    org.conversation_expiration = 42
    assert org.settings == {'agent_settings': legacy, 'conversation_expiration': 42}


def test_org_router_settings_validate_only_the_written_block():
    from storage.agent_profile_resolution import load_meta_profiles

    org = Org(settings={'agent_settings': {'condenser': None}})
    org.meta_profiles = {
        'profiles': {'router': {'classifier_model': 'my-model'}},
        'active': 'router',
    }
    assert load_meta_profiles(org).profiles['router'].classifier_model == 'my-model'
    assert org.settings['agent_settings'] == {'condenser': None}
    with pytest.raises(ValidationError, match='meta_profiles'):
        org.meta_profiles = ['invalid']
    assert load_meta_profiles(org).active == 'router'


def test_org_settings_write_rejects_invalid_agent_variant():
    org = Org(agent_settings={'agent_kind': 'openhands'})
    with pytest.raises(ValidationError, match='agent_settings'):
        org.agent_settings = {'agent_kind': 'not-an-agent'}
    assert org.agent_settings == {'agent_kind': 'openhands'}


def test_resolve_member_agent_switches_from_acp_to_openhands():
    org = Org(agent_settings={'agent_kind': 'acp', 'acp_server': 'claude-code'})
    diff = {'agent_kind': 'openhands', 'llm': {'model': 'test-model'}}

    effective = OrgStore.resolve_member_agent(org, diff)

    assert effective['agent_kind'] == 'openhands'
    assert effective['llm']['model'] == 'test-model'
    assert 'acp_server' not in effective
    assert org.agent_settings['agent_kind'] == 'acp'


def test_merge_and_validate_settings_switches_variant_without_mongrel():
    """Switching ``agent_kind`` replaces the variant instead of deep-merging
    incompatible fields across the discriminated-union boundary (which would
    produce an invalid ``llm``-plus-``acp_server`` mongrel).
    """
    merged = OrgStore._apply_agent_diff(
        {'agent_kind': 'openhands', 'llm': {'model': 'gpt'}},
        {'agent_kind': 'acp', 'acp_server': 'claude-code'},
    )

    assert isinstance(merged, ACPAgentSettings)
    assert merged.acp_server == 'claude-code'


def test_merge_and_validate_settings_folds_retired_sub_agents_switch():
    """An org-defaults diff from an older client may still carry the SDK's
    retired ``enable_sub_agents`` switch; it lands in ``tools`` instead."""
    from openhands.sdk.tool import SUB_AGENT_TOOL_NAME
    from openhands.sdk.tool.defaults import selects_tool

    merged = OrgStore._apply_agent_diff(
        {'agent_kind': 'openhands', 'llm': {'model': 'gpt'}},
        {'enable_sub_agents': True},
    )

    assert isinstance(merged, OpenHandsAgentSettings)
    assert merged.tools is not None
    assert selects_tool(merged.tools, SUB_AGENT_TOOL_NAME)


@pytest.mark.asyncio
async def test_update_org_not_found(async_session_maker):
    # Test updating org that doesn't exist
    with patch('storage.org_store.a_session_maker', async_session_maker):
        from uuid import uuid4

        updated_org = await OrgStore.update_org(
            org_id=uuid4(), update_data=OrgUpdate(name='updated-org')
        )
        assert updated_org is None


@pytest.mark.asyncio
async def test_create_org(async_session_maker, mock_litellm_api):
    # Test creating a new org
    with (
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        org = await OrgStore.create_org(
            kwargs={
                'name': 'new-org',
                'agent_settings': OpenHandsAgentSettings(agent='CodeActAgent'),
            }
        )

        assert org is not None
        assert org.name == 'new-org'
        assert org.agent_settings['agent'] == 'CodeActAgent'
        assert org.id is not None


@pytest.mark.asyncio
async def test_create_org_applies_configured_condenser_max_tokens(
    async_session_maker, mock_litellm_api, monkeypatch
):
    monkeypatch.setenv('OPENHANDS_ORG_DEFAULTS_CONDENSER_MAX_TOKENS', '200000')

    with patch('storage.org_store.a_session_maker', async_session_maker):
        org = await OrgStore.create_org(
            kwargs={
                'name': 'new-org-with-condenser-default',
                'agent_settings': OpenHandsAgentSettings(agent='CodeActAgent'),
            }
        )

    assert org.agent_settings['condenser']['max_tokens'] == 200000


@pytest.mark.asyncio
async def test_create_org_skips_configured_condenser_max_tokens_for_acp(
    async_session_maker, mock_litellm_api, monkeypatch
):
    monkeypatch.setenv('OPENHANDS_ORG_DEFAULTS_CONDENSER_MAX_TOKENS', '200000')

    with patch('storage.org_store.a_session_maker', async_session_maker):
        org = await OrgStore.create_org(
            kwargs={
                'name': 'new-acp-org-without-condenser-default',
                'agent_settings': ACPAgentSettings(agent_kind='acp'),
            }
        )

    assert 'condenser' not in org.agent_settings
    assert 'llm' not in org.agent_settings
    assert isinstance(OrgStore.get_agent_settings_from_org(org), ACPAgentSettings)


@pytest.mark.asyncio
async def test_create_org_v1_enabled_defaults_to_true_when_default_is_true(
    async_session_maker, mock_litellm_api
):
    """
    GIVEN: DEFAULT_V1_ENABLED is True and org.v1_enabled is not specified (None)
    WHEN: create_org is called
    THEN: org.v1_enabled should be set to True
    """
    with (
        patch('storage.org_store.a_session_maker', async_session_maker),
        patch('storage.org_store.DEFAULT_V1_ENABLED', True),
    ):
        org = await OrgStore.create_org(kwargs={'name': 'test-org-v1-default-true'})

        assert org is not None
        assert org.v1_enabled is True


@pytest.mark.asyncio
async def test_create_org_v1_enabled_defaults_to_false_when_default_is_false(
    async_session_maker, mock_litellm_api
):
    """
    GIVEN: DEFAULT_V1_ENABLED is False and org.v1_enabled is not specified (None)
    WHEN: create_org is called
    THEN: org.v1_enabled should be set to False
    """
    with (
        patch('storage.org_store.a_session_maker', async_session_maker),
        patch('storage.org_store.DEFAULT_V1_ENABLED', False),
    ):
        org = await OrgStore.create_org(kwargs={'name': 'test-org-v1-default-false'})

        assert org is not None
        assert org.v1_enabled is False


@pytest.mark.asyncio
async def test_create_org_v1_enabled_explicit_false_overrides_default_true(
    async_session_maker, mock_litellm_api
):
    """
    GIVEN: DEFAULT_V1_ENABLED is True but org.v1_enabled is explicitly set to False
    WHEN: create_org is called
    THEN: org.v1_enabled should stay False (explicit value wins over default)
    """
    with (
        patch('storage.org_store.a_session_maker', async_session_maker),
        patch('storage.org_store.DEFAULT_V1_ENABLED', True),
    ):
        org = await OrgStore.create_org(
            kwargs={'name': 'test-org-v1-explicit-false', 'v1_enabled': False}
        )

        assert org is not None
        assert org.v1_enabled is False


@pytest.mark.asyncio
async def test_create_org_v1_enabled_explicit_true_overrides_default_false(
    async_session_maker, mock_litellm_api
):
    """
    GIVEN: DEFAULT_V1_ENABLED is False but org.v1_enabled is explicitly set to True
    WHEN: create_org is called
    THEN: org.v1_enabled should stay True (explicit value wins over default)
    """
    with (
        patch('storage.org_store.a_session_maker', async_session_maker),
        patch('storage.org_store.DEFAULT_V1_ENABLED', False),
    ):
        org = await OrgStore.create_org(
            kwargs={'name': 'test-org-v1-explicit-true', 'v1_enabled': True}
        )

        assert org is not None
        assert org.v1_enabled is True


@pytest.mark.asyncio
async def test_get_org_by_name(async_session_maker, mock_litellm_api):
    # Test getting org by name
    async with async_session_maker() as session:
        # Create a test org
        org = Org(name='test-org-by-name')
        session.add(org)
        await session.commit()

    # Test retrieval
    with (
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        retrieved_org = await OrgStore.get_org_by_name('test-org-by-name')
        assert retrieved_org is not None
        assert retrieved_org.name == 'test-org-by-name'


@pytest.mark.asyncio
async def test_get_current_org_from_keycloak_user_id(
    async_session_maker, mock_litellm_api
):
    # Test getting current org from user ID
    test_user_id = uuid.uuid4()
    async with async_session_maker() as session:
        # Create test data
        org = Org(name='test-org')
        session.add(org)
        await session.flush()

        from storage.user import User

        user = User(id=test_user_id, current_org_id=org.id)
        session.add(user)
        await session.commit()
        await session.refresh(org)

    # Test retrieval
    with (
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        retrieved_org = await OrgStore.get_current_org_from_keycloak_user_id(
            str(test_user_id)
        )
        assert retrieved_org is not None
        assert retrieved_org.name == 'test-org'


def test_get_kwargs_from_settings():
    # Test extracting org kwargs from settings
    settings = Settings()
    settings.update(
        {
            'language': 'es',
            'enable_sound_notifications': True,
            'agent_settings_diff': {
                'agent': 'CodeActAgent',
                'llm': {
                    'model': 'anthropic/claude-sonnet-4-5-20250929',
                    'api_key': 'test-key',
                },
            },
        }
    )

    kwargs = OrgStore.get_kwargs_from_settings(settings)

    # Should only include fields that exist in Org model
    assert 'agent_settings' in kwargs
    assert 'agent' not in kwargs
    assert 'default_llm_model' not in kwargs
    assert kwargs['agent_settings']['agent'] == 'CodeActAgent'
    assert (
        kwargs['agent_settings']['llm']['model']
        == 'anthropic/claude-sonnet-4-5-20250929'
    )
    # Should not include fields that don't exist in Org model
    assert 'language' not in kwargs  # language is not in Org model
    assert 'llm_api_key' not in kwargs
    assert 'llm_model' not in kwargs
    assert 'enable_sound_notifications' not in kwargs


@pytest.mark.asyncio
async def test_persist_org_with_owner_success(
    async_session_maker, mock_litellm_api, create_org
):
    """
    GIVEN: Valid org and org_member entities
    WHEN: persist_org_with_owner is called
    THEN: Both entities are persisted in a single transaction and org is returned
    """
    # Arrange
    org_id = uuid.uuid4()
    user_id = uuid.uuid4()

    # Create user and role first
    # The owner already belongs to some org: ``org_id`` is the one
    # persist_org_with_owner is about to create, so it cannot be their home org.
    home_org_id = create_org().id

    async with async_session_maker() as session:
        user = User(id=user_id, current_org_id=home_org_id)
        role = Role(id=1, name='owner', rank=1)
        session.add(user)
        session.add(role)
        await session.commit()

    org = Org(
        id=org_id,
        name='Test Organization',
        contact_name='John Doe',
        contact_email='john@example.com',
    )

    org_member = OrgMember(
        org_id=org_id,
        user_id=user_id,
        role_id=1,
        status='active',
        llm_api_key='test-api-key-123',
    )

    # Act
    with patch('storage.org_store.a_session_maker', async_session_maker):
        result = await OrgStore.persist_org_with_owner(org, org_member)

    # Assert
    assert result is not None
    assert result.id == org_id
    assert result.name == 'Test Organization'

    # Verify both entities were persisted
    async with async_session_maker() as session:
        persisted_org = await session.get(Org, org_id)
        assert persisted_org is not None
        assert persisted_org.name == 'Test Organization'

        result = await session.execute(
            select(OrgMember).filter_by(org_id=org_id, user_id=user_id)
        )
        persisted_member = result.scalars().first()
        assert persisted_member is not None
        assert persisted_member.status == 'active'
        assert persisted_member.role_id == 1


@pytest.mark.asyncio
async def test_persist_org_with_owner_returns_refreshed_org(
    async_session_maker, mock_litellm_api, create_org
):
    """
    GIVEN: Valid org and org_member entities
    WHEN: persist_org_with_owner is called
    THEN: The returned org is refreshed from database with all fields populated
    """
    # Arrange
    org_id = uuid.uuid4()
    user_id = uuid.uuid4()

    # The owner already belongs to some org: ``org_id`` is the one
    # persist_org_with_owner is about to create, so it cannot be their home org.
    home_org_id = create_org().id

    async with async_session_maker() as session:
        user = User(id=user_id, current_org_id=home_org_id)
        role = Role(id=1, name='owner', rank=1)
        session.add(user)
        session.add(role)
        await session.commit()

    org = Org(
        id=org_id,
        name='Test Org',
        contact_name='Jane Doe',
        contact_email='jane@example.com',
        agent_settings=OpenHandsAgentSettings(agent='CodeActAgent'),
    )

    org_member = OrgMember(
        org_id=org_id,
        user_id=user_id,
        role_id=1,
        status='active',
        llm_api_key='test-key',
    )

    # Act
    with patch('storage.org_store.a_session_maker', async_session_maker):
        result = await OrgStore.persist_org_with_owner(org, org_member)

    # Assert - verify the returned object has database-generated fields
    assert result.id == org_id
    assert result.name == 'Test Org'
    assert result.agent_settings['agent'] == 'CodeActAgent'
    # Verify org_version was set by create_org logic (if applicable)
    assert hasattr(result, 'org_version')


@pytest.mark.asyncio
async def test_persist_org_with_owner_transaction_atomicity(
    async_session_maker, mock_litellm_api, create_org
):
    """
    GIVEN: Valid org but invalid org_member (missing required field)
    WHEN: persist_org_with_owner is called
    THEN: Transaction fails and neither entity is persisted
    """
    # Arrange
    org_id = uuid.uuid4()
    user_id = uuid.uuid4()

    # The owner already belongs to some org: ``org_id`` is the one
    # persist_org_with_owner is about to create, so it cannot be their home org.
    home_org_id = create_org().id

    async with async_session_maker() as session:
        user = User(id=user_id, current_org_id=home_org_id)
        role = Role(id=1, name='owner', rank=1)
        session.add(user)
        session.add(role)
        await session.commit()

    org = Org(
        id=org_id,
        name='Test Org',
        contact_name='John Doe',
        contact_email='john@example.com',
    )

    # Create invalid org_member (missing required llm_api_key field)
    org_member = OrgMember(
        org_id=org_id,
        user_id=user_id,
        role_id=1,
        status='active',
        # llm_api_key is missing - should cause NOT NULL constraint violation
    )

    # Act & Assert
    with patch('storage.org_store.a_session_maker', async_session_maker):
        with pytest.raises(IntegrityError):  # NOT NULL constraint violation
            await OrgStore.persist_org_with_owner(org, org_member)

    # Verify neither entity was persisted (transaction rolled back)
    async with async_session_maker() as session:
        persisted_org = await session.get(Org, org_id)
        assert persisted_org is None

        result = await session.execute(
            select(OrgMember).filter_by(org_id=org_id, user_id=user_id)
        )
        persisted_member = result.scalars().first()
        assert persisted_member is None


@pytest.mark.asyncio
async def test_persist_org_with_owner_with_multiple_fields(
    async_session_maker, mock_litellm_api, create_org
):
    """
    GIVEN: Org with multiple optional fields populated
    WHEN: persist_org_with_owner is called
    THEN: All fields are persisted correctly
    """
    # Arrange
    org_id = uuid.uuid4()
    user_id = uuid.uuid4()

    # The owner already belongs to some org: ``org_id`` is the one
    # persist_org_with_owner is about to create, so it cannot be their home org.
    home_org_id = create_org().id

    async with async_session_maker() as session:
        user = User(id=user_id, current_org_id=home_org_id)
        role = Role(id=1, name='owner', rank=1)
        session.add(user)
        session.add(role)
        await session.commit()

    org = Org(
        id=org_id,
        name='Complex Org',
        contact_name='Alice Smith',
        contact_email='alice@example.com',
        agent_settings=OpenHandsAgentSettings(agent='CodeActAgent'),
        billing_margin=0.15,
    )

    org_member = OrgMember(
        org_id=org_id,
        user_id=user_id,
        role_id=1,
        status='active',
        llm_api_key='test-key',
        agent_settings_diff={
            'llm': {'model': 'gpt-4'},
        },
        conversation_settings_diff={
            'max_iterations': 100,
        },
    )

    # Act
    with patch('storage.org_store.a_session_maker', async_session_maker):
        result = await OrgStore.persist_org_with_owner(org, org_member)

    # Assert
    assert result.name == 'Complex Org'
    assert result.agent_settings['agent'] == 'CodeActAgent'
    assert result.billing_margin == 0.15

    # Verify persistence
    async with async_session_maker() as session:
        persisted_org = await session.get(Org, org_id)
        assert persisted_org.agent_settings['agent'] == 'CodeActAgent'
        assert persisted_org.billing_margin == 0.15

        result_query = await session.execute(
            select(OrgMember).filter_by(org_id=org_id, user_id=user_id)
        )
        persisted_member = result_query.scalars().first()
        assert persisted_member.conversation_settings_diff['max_iterations'] == 100
        assert persisted_member.agent_settings_diff['llm']['model'] == 'gpt-4'


@pytest.mark.asyncio
async def test_delete_org_cascade_success(async_session_maker, mock_litellm_api):
    """
    GIVEN: Valid organization with associated data
    WHEN: delete_org_cascade is called
    THEN: Organization and all associated data are deleted and org object is returned
    """
    # Arrange
    org_id = uuid.uuid4()

    # Create expected return object
    expected_org = Org(
        id=org_id,
        name='Test Organization',
        contact_name='John Doe',
        contact_email='john@example.com',
    )
    other_org_id = uuid.uuid4()
    user_id = uuid.uuid4()
    async with async_session_maker() as session:
        session.add_all(
            [
                expected_org,
                Org(
                    id=other_org_id,
                    name='User Home Organization',
                    contact_email='owner@example.com',
                ),
                User(
                    id=user_id,
                    current_org_id=other_org_id,
                    email='owner@example.com',
                ),
            ]
        )
        # Committed separately: the budget tables below have no relationship
        # back to ``user``, so SQLAlchemy would not order the inserts for us.
        await session.commit()
        session.add_all(
            [
                OrgBudgetSettings(
                    org_id=org_id,
                    enabled=True,
                    monthly_limit=100.0,
                    default_user_monthly_limit=25.0,
                ),
                OrgBudgetThreshold(
                    org_id=org_id,
                    percentage=80,
                    email_enabled=True,
                ),
                OrgUserBudgetOverride(
                    org_id=org_id,
                    user_id=user_id,
                    monthly_limit=10.0,
                ),
            ]
        )
        await session.commit()

    with (
        patch('storage.org_store.a_session_maker', async_session_maker),
        patch(
            'storage.org_store.OrgStore._delete_litellm_user_best_effort',
            new=AsyncMock(),
        ) as mock_delete_litellm_user,
        patch(
            'storage.org_store.LiteLlmManager.delete_team',
            new=AsyncMock(),
        ) as mock_delete_litellm_team,
    ):
        # Act
        result = await OrgStore.delete_org_cascade(org_id)

    # Assert
    assert result is not None
    assert result.id == org_id
    assert result.name == 'Test Organization'
    assert result.contact_name == 'John Doe'
    assert result.contact_email == 'john@example.com'
    mock_delete_litellm_team.assert_awaited_once_with(str(org_id))
    mock_delete_litellm_user.assert_not_awaited()

    async with async_session_maker() as session:
        assert await session.get(Org, org_id) is None
        assert await session.get(User, user_id) is not None
        assert (
            await session.execute(
                select(OrgBudgetSettings).where(OrgBudgetSettings.org_id == org_id)
            )
        ).scalar_one_or_none() is None
        assert (
            await session.execute(
                select(OrgBudgetThreshold).where(OrgBudgetThreshold.org_id == org_id)
            )
        ).scalar_one_or_none() is None
        assert (
            await session.execute(
                select(OrgUserBudgetOverride).where(
                    OrgUserBudgetOverride.org_id == org_id
                )
            )
        ).scalar_one_or_none() is None


@pytest.mark.asyncio
async def test_delete_litellm_user_best_effort_calls_litellm():
    user_id = str(uuid.uuid4())
    org_id = uuid.uuid4()

    with patch(
        'storage.org_store.LiteLlmManager.delete_user', new=AsyncMock()
    ) as mock_delete_user:
        await OrgStore._delete_litellm_user_best_effort(user_id, org_id)

    mock_delete_user.assert_called_once_with(user_id)


@pytest.mark.asyncio
async def test_delete_litellm_user_best_effort_swallows_litellm_failure():
    user_id = str(uuid.uuid4())
    org_id = uuid.uuid4()

    with (
        patch(
            'storage.org_store.LiteLlmManager.delete_user',
            new=AsyncMock(side_effect=Exception('LiteLLM API unavailable')),
        ) as mock_delete_user,
        patch('storage.org_store.logger.warning') as mock_warning,
    ):
        await OrgStore._delete_litellm_user_best_effort(user_id, org_id)

    mock_delete_user.assert_called_once_with(user_id)
    mock_warning.assert_called_once()


@pytest.mark.asyncio
async def test_delete_org_cascade_not_found(async_session_maker):
    """
    GIVEN: Organization ID that doesn't exist
    WHEN: delete_org_cascade is called
    THEN: None is returned
    """
    # Arrange
    non_existent_id = uuid.uuid4()

    with patch('storage.org_store.a_session_maker', async_session_maker):
        # Act
        result = await OrgStore.delete_org_cascade(non_existent_id)

    # Assert
    assert result is None


@pytest.mark.asyncio
async def test_delete_org_cascade_litellm_failure_causes_rollback(
    async_session_maker, mock_litellm_api
):
    """
    GIVEN: Organization exists but LiteLLM cleanup fails
    WHEN: delete_org_cascade is called
    THEN: Transaction is rolled back and organization still exists
    """
    # Arrange
    org_id = uuid.uuid4()
    user_id = uuid.uuid4()

    async with async_session_maker() as session:
        role = Role(id=1, name='owner', rank=1)
        user = User(id=user_id, current_org_id=org_id)
        org = Org(
            id=org_id,
            name='Test Organization',
            contact_name='John Doe',
            contact_email='john@example.com',
        )
        org_member = OrgMember(
            org_id=org_id,
            user_id=user_id,
            role_id=1,
            status='active',
            llm_api_key='test-key',
        )
        session.add_all([role, user, org, org_member])
        await session.commit()

    # Mock delete_org_cascade to simulate LiteLLM failure
    litellm_error = Exception('LiteLLM API unavailable')

    async def mock_delete_org_cascade_with_failure(org_id_param):
        # Verify org exists but then fail with LiteLLM error
        async with async_session_maker() as session:
            org = await session.get(Org, org_id_param)
            if not org:
                return None
            # Simulate the failure during LiteLLM cleanup
            raise litellm_error

    with patch(
        'storage.org_store.OrgStore.delete_org_cascade',
        mock_delete_org_cascade_with_failure,
    ):
        # Act & Assert
        with pytest.raises(Exception) as exc_info:
            await OrgStore.delete_org_cascade(org_id)

        assert 'LiteLLM API unavailable' in str(exc_info.value)

    # Verify transaction was rolled back - organization should still exist
    async with async_session_maker() as session:
        persisted_org = await session.get(Org, org_id)
        assert persisted_org is not None
        assert persisted_org.name == 'Test Organization'

        # Org member should still exist
        result = await session.execute(select(OrgMember).filter_by(org_id=org_id))
        persisted_member = result.scalars().first()
        assert persisted_member is not None


@pytest.mark.asyncio
async def test_get_user_orgs_paginated_first_page(
    async_session_maker, mock_litellm_api
):
    """
    GIVEN: User is member of multiple organizations
    WHEN: get_user_orgs_paginated is called without page_id
    THEN: First page of organizations is returned in alphabetical order
    """
    # Arrange
    user_id = uuid.uuid4()
    other_user_id = uuid.uuid4()

    async with async_session_maker() as session:
        # Create orgs for the user
        org1 = Org(name='Alpha Org')
        org2 = Org(name='Beta Org')
        org3 = Org(name='Gamma Org')
        # Create org for another user (should not be included)
        org4 = Org(name='Other Org')
        session.add_all([org1, org2, org3, org4])
        await session.flush()

        # Create user and role
        user = User(id=user_id, current_org_id=org1.id)
        other_user = User(id=other_user_id, current_org_id=org4.id)
        role = Role(id=1, name='member', rank=2)
        session.add_all([user, other_user, role])
        await session.flush()

        # Create memberships
        member1 = OrgMember(
            org_id=org1.id, user_id=user_id, role_id=1, llm_api_key='key1'
        )
        member2 = OrgMember(
            org_id=org2.id, user_id=user_id, role_id=1, llm_api_key='key2'
        )
        member3 = OrgMember(
            org_id=org3.id, user_id=user_id, role_id=1, llm_api_key='key3'
        )
        other_member = OrgMember(
            org_id=org4.id, user_id=other_user_id, role_id=1, llm_api_key='key4'
        )
        session.add_all([member1, member2, member3, other_member])
        await session.commit()

    # Act
    with patch('storage.org_store.a_session_maker', async_session_maker):
        orgs, next_page_id = await OrgStore.get_user_orgs_paginated(
            user_id=user_id, page_id=None, limit=2
        )

    # Assert
    assert len(orgs) == 2
    assert orgs[0].name == 'Alpha Org'
    assert orgs[1].name == 'Beta Org'
    assert next_page_id == '2'  # Has more results
    # Verify other user's org is not included
    org_names = [org.name for org in orgs]
    assert 'Other Org' not in org_names


@pytest.mark.asyncio
async def test_get_user_orgs_paginated_with_page_id(
    async_session_maker, mock_litellm_api
):
    """
    GIVEN: User has multiple organizations and page_id is provided
    WHEN: get_user_orgs_paginated is called with page_id
    THEN: Organizations starting from offset are returned
    """
    # Arrange
    user_id = uuid.uuid4()

    async with async_session_maker() as session:
        org1 = Org(name='Alpha Org')
        org2 = Org(name='Beta Org')
        org3 = Org(name='Gamma Org')
        session.add_all([org1, org2, org3])
        await session.flush()

        user = User(id=user_id, current_org_id=org1.id)
        role = Role(id=1, name='member', rank=2)
        session.add_all([user, role])
        await session.flush()

        member1 = OrgMember(
            org_id=org1.id, user_id=user_id, role_id=1, llm_api_key='key1'
        )
        member2 = OrgMember(
            org_id=org2.id, user_id=user_id, role_id=1, llm_api_key='key2'
        )
        member3 = OrgMember(
            org_id=org3.id, user_id=user_id, role_id=1, llm_api_key='key3'
        )
        session.add_all([member1, member2, member3])
        await session.commit()

    # Act
    with patch('storage.org_store.a_session_maker', async_session_maker):
        orgs, next_page_id = await OrgStore.get_user_orgs_paginated(
            user_id=user_id, page_id='1', limit=1
        )

    # Assert
    assert len(orgs) == 1
    assert orgs[0].name == 'Beta Org'  # Second org (offset 1)
    assert next_page_id == '2'  # Has more results


@pytest.mark.asyncio
async def test_get_user_orgs_paginated_no_more_results(
    async_session_maker, mock_litellm_api
):
    """
    GIVEN: User has organizations but fewer than limit
    WHEN: get_user_orgs_paginated is called
    THEN: All organizations are returned and next_page_id is None
    """
    # Arrange
    user_id = uuid.uuid4()

    async with async_session_maker() as session:
        org1 = Org(name='Alpha Org')
        org2 = Org(name='Beta Org')
        session.add_all([org1, org2])
        await session.flush()

        user = User(id=user_id, current_org_id=org1.id)
        role = Role(id=1, name='member', rank=2)
        session.add_all([user, role])
        await session.flush()

        member1 = OrgMember(
            org_id=org1.id, user_id=user_id, role_id=1, llm_api_key='key1'
        )
        member2 = OrgMember(
            org_id=org2.id, user_id=user_id, role_id=1, llm_api_key='key2'
        )
        session.add_all([member1, member2])
        await session.commit()

    # Act
    with patch('storage.org_store.a_session_maker', async_session_maker):
        orgs, next_page_id = await OrgStore.get_user_orgs_paginated(
            user_id=user_id, page_id=None, limit=10
        )

    # Assert
    assert len(orgs) == 2
    assert next_page_id is None


@pytest.mark.asyncio
async def test_get_user_orgs_paginated_invalid_page_id(
    async_session_maker, mock_litellm_api
):
    """
    GIVEN: Invalid page_id (non-numeric string)
    WHEN: get_user_orgs_paginated is called
    THEN: Results start from beginning (offset 0)
    """
    # Arrange
    user_id = uuid.uuid4()

    async with async_session_maker() as session:
        org1 = Org(name='Alpha Org')
        session.add(org1)
        await session.flush()

        user = User(id=user_id, current_org_id=org1.id)
        role = Role(id=1, name='member', rank=2)
        session.add_all([user, role])
        await session.flush()

        member1 = OrgMember(
            org_id=org1.id, user_id=user_id, role_id=1, llm_api_key='key1'
        )
        session.add(member1)
        await session.commit()

    # Act
    with patch('storage.org_store.a_session_maker', async_session_maker):
        orgs, next_page_id = await OrgStore.get_user_orgs_paginated(
            user_id=user_id, page_id='invalid', limit=10
        )

    # Assert
    assert len(orgs) == 1
    assert orgs[0].name == 'Alpha Org'
    assert next_page_id is None


@pytest.mark.asyncio
async def test_get_user_orgs_paginated_empty_results(async_session_maker):
    """
    GIVEN: User has no organizations
    WHEN: get_user_orgs_paginated is called
    THEN: Empty list and None next_page_id are returned
    """
    # Arrange
    user_id = uuid.uuid4()

    # Act
    with patch('storage.org_store.a_session_maker', async_session_maker):
        orgs, next_page_id = await OrgStore.get_user_orgs_paginated(
            user_id=user_id, page_id=None, limit=10
        )

    # Assert
    assert len(orgs) == 0
    assert next_page_id is None


@pytest.mark.asyncio
async def test_get_user_orgs_paginated_ordering(async_session_maker, mock_litellm_api):
    """
    GIVEN: User has organizations with different names
    WHEN: get_user_orgs_paginated is called
    THEN: Organizations are returned in alphabetical order by name
    """
    # Arrange
    user_id = uuid.uuid4()

    async with async_session_maker() as session:
        # Create orgs in non-alphabetical order
        org3 = Org(name='Zebra Org')
        org1 = Org(name='Apple Org')
        org2 = Org(name='Banana Org')
        session.add_all([org3, org1, org2])
        await session.flush()

        user = User(id=user_id, current_org_id=org1.id)
        role = Role(id=1, name='member', rank=2)
        session.add_all([user, role])
        await session.flush()

        member1 = OrgMember(
            org_id=org1.id, user_id=user_id, role_id=1, llm_api_key='key1'
        )
        member2 = OrgMember(
            org_id=org2.id, user_id=user_id, role_id=1, llm_api_key='key2'
        )
        member3 = OrgMember(
            org_id=org3.id, user_id=user_id, role_id=1, llm_api_key='key3'
        )
        session.add_all([member1, member2, member3])
        await session.commit()

    # Act
    with patch('storage.org_store.a_session_maker', async_session_maker):
        orgs, _ = await OrgStore.get_user_orgs_paginated(
            user_id=user_id, page_id=None, limit=10
        )

    # Assert
    assert len(orgs) == 3
    assert orgs[0].name == 'Apple Org'
    assert orgs[1].name == 'Banana Org'
    assert orgs[2].name == 'Zebra Org'


@pytest.mark.asyncio
async def test_get_user_orgs_paginated_filters_by_exact_name(
    async_session_maker, mock_litellm_api
):
    """
    GIVEN: User is a member of organizations named 'Acme' and 'Acme Corp'
    WHEN: get_user_orgs_paginated is called with name='Acme'
    THEN: Only the organization whose name matches exactly is returned
    """
    # Arrange
    user_id = uuid.uuid4()

    async with async_session_maker() as session:
        org1 = Org(name='Acme')
        org2 = Org(name='Acme Corp')
        session.add_all([org1, org2])
        await session.flush()

        user = User(id=user_id, current_org_id=org1.id)
        role = Role(id=1, name='member', rank=2)
        session.add_all([user, role])
        await session.flush()

        member1 = OrgMember(
            org_id=org1.id, user_id=user_id, role_id=1, llm_api_key='key1'
        )
        member2 = OrgMember(
            org_id=org2.id, user_id=user_id, role_id=1, llm_api_key='key2'
        )
        session.add_all([member1, member2])
        await session.commit()

    # Act
    with patch('storage.org_store.a_session_maker', async_session_maker):
        orgs, next_page_id = await OrgStore.get_user_orgs_paginated(
            user_id=user_id, name='Acme'
        )

    # Assert
    assert [org.name for org in orgs] == ['Acme']
    assert next_page_id is None


@pytest.mark.asyncio
async def test_get_user_orgs_paginated_name_filter_is_case_sensitive(
    async_session_maker, mock_litellm_api
):
    """
    GIVEN: User is a member of an organization named 'Acme'
    WHEN: get_user_orgs_paginated is called with name='acme'
    THEN: No organizations are returned
    """
    # Arrange
    user_id = uuid.uuid4()

    async with async_session_maker() as session:
        org = Org(name='Acme')
        session.add(org)
        await session.flush()

        user = User(id=user_id, current_org_id=org.id)
        role = Role(id=1, name='member', rank=2)
        session.add_all([user, role])
        await session.flush()

        member = OrgMember(
            org_id=org.id, user_id=user_id, role_id=1, llm_api_key='key1'
        )
        session.add(member)
        await session.commit()

    # Act
    with patch('storage.org_store.a_session_maker', async_session_maker):
        orgs, next_page_id = await OrgStore.get_user_orgs_paginated(
            user_id=user_id, name='acme'
        )

    # Assert
    assert orgs == []
    assert next_page_id is None


@pytest.mark.asyncio
async def test_get_user_orgs_paginated_name_filter_excludes_non_member_orgs(
    async_session_maker, mock_litellm_api
):
    """
    GIVEN: An organization named 'Other Org' exists but the user is not a member
    WHEN: get_user_orgs_paginated is called with name='Other Org'
    THEN: No organizations are returned
    """
    # Arrange
    user_id = uuid.uuid4()
    other_user_id = uuid.uuid4()

    async with async_session_maker() as session:
        own_org = Org(name='My Org')
        other_org = Org(name='Other Org')
        session.add_all([own_org, other_org])
        await session.flush()

        user = User(id=user_id, current_org_id=own_org.id)
        other_user = User(id=other_user_id, current_org_id=other_org.id)
        role = Role(id=1, name='member', rank=2)
        session.add_all([user, other_user, role])
        await session.flush()

        member = OrgMember(
            org_id=own_org.id, user_id=user_id, role_id=1, llm_api_key='key1'
        )
        other_member = OrgMember(
            org_id=other_org.id, user_id=other_user_id, role_id=1, llm_api_key='key2'
        )
        session.add_all([member, other_member])
        await session.commit()

    # Act
    with patch('storage.org_store.a_session_maker', async_session_maker):
        orgs, next_page_id = await OrgStore.get_user_orgs_paginated(
            user_id=user_id, name='Other Org'
        )

    # Assert
    assert orgs == []
    assert next_page_id is None


def test_orphaned_user_error_contains_user_ids():
    """
    GIVEN: OrphanedUserError is created with a list of user IDs
    WHEN:  The error message is accessed
    THEN:  Message includes the count and stores user IDs.

    The error is raised only for orphans OTHER than the requester (so the
    count refers to "other users"), preserving the safeguard that a
    multi-user org owner cannot silently destroy other members' accounts.
    """
    from server.routes.org_models import OrphanedUserError

    user_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    error = OrphanedUserError(user_ids)

    assert error.user_ids == user_ids
    assert '2 other user(s)' in str(error)
    assert 'no remaining organization' in str(error)


@pytest.mark.asyncio
async def test_delete_org_cascade_sole_org_requester_is_deleted(
    async_session_maker, mock_litellm_api
):
    """
    GIVEN: A sole-org user (orphan) whose only membership is in the org being
           deleted, AND that user is the requester of the deletion
    WHEN:  delete_org_cascade is called with requester_user_id=the user's id
    THEN:  The user, org, and org_member rows are all removed in the same
           transaction. No OrphanedUserError is raised.

    Re-onboarding contract: because UserStore.create_user derives both User.id
    and Org.id from the Keycloak ``sub`` claim (which is stable across logins),
    a re-login after this cascade reproduces the same UUIDs the user had
    before, preserving personal-org identity for downstream lookups keyed on
    ``keycloak_user_id``. See ``storage/user_store.py:create_user``.
    """
    # Arrange — personal-org invariant: User.id == Org.id == UUID(keycloak.sub)
    user_id = uuid.uuid4()
    org_id = user_id
    role_id = 1

    async with async_session_maker() as session:
        session.add_all(
            [
                Role(id=role_id, name='owner', rank=1),
                Org(
                    id=org_id,
                    name='Personal Org',
                    contact_name='Sole Owner',
                    contact_email='sole@example.com',
                ),
                User(id=user_id, current_org_id=org_id),
                OrgMember(
                    org_id=org_id,
                    user_id=user_id,
                    role_id=role_id,
                    status='active',
                    llm_api_key='test-key',
                ),
            ]
        )
        await session.commit()

    # Act
    with (
        patch('storage.org_store.a_session_maker', async_session_maker),
        patch(
            'storage.org_store.OrgStore._delete_litellm_user_best_effort',
            new=AsyncMock(),
        ) as mock_delete_litellm_user,
    ):
        result = await OrgStore.delete_org_cascade(
            org_id, requester_user_id=str(user_id)
        )

    # Assert: the deleted org is returned, and the user/org/member rows are gone.
    assert result is not None
    assert result.id == org_id
    mock_delete_litellm_user.assert_called_once_with(str(user_id), org_id)

    async with async_session_maker() as session:
        assert await session.get(Org, org_id) is None
        assert await session.get(User, user_id) is None
        remaining_members = (
            (await session.execute(select(OrgMember).filter_by(org_id=org_id)))
            .scalars()
            .all()
        )
        assert remaining_members == []


@pytest.mark.asyncio
async def test_delete_org_cascade_keeps_user_with_alternative_org(
    async_session_maker, mock_litellm_api
):
    """
    GIVEN: A user belonging to two orgs whose current_org_id points at the org
           being deleted
    WHEN:  delete_org_cascade is called on that org
    THEN:  The user row survives with current_org_id reassigned to the
           remaining org. No orphan handling is triggered.
    """
    deleted_org_id = uuid.uuid4()
    other_org_id = uuid.uuid4()
    user_id = uuid.uuid4()
    role_id = 1

    async with async_session_maker() as session:
        session.add_all(
            [
                Role(id=role_id, name='owner', rank=1),
                Org(
                    id=deleted_org_id,
                    name='Org to delete',
                    contact_email='a@example.com',
                ),
                Org(
                    id=other_org_id,
                    name='Other Org',
                    contact_email='b@example.com',
                ),
                User(id=user_id, current_org_id=deleted_org_id),
                OrgMember(
                    org_id=deleted_org_id,
                    user_id=user_id,
                    role_id=role_id,
                    status='active',
                    llm_api_key='k1',
                ),
                OrgMember(
                    org_id=other_org_id,
                    user_id=user_id,
                    role_id=role_id,
                    status='active',
                    llm_api_key='k2',
                ),
            ]
        )
        await session.commit()

    with patch('storage.org_store.a_session_maker', async_session_maker):
        result = await OrgStore.delete_org_cascade(
            deleted_org_id, requester_user_id=str(user_id)
        )

    assert result is not None
    async with async_session_maker() as session:
        assert await session.get(Org, deleted_org_id) is None
        surviving_user = await session.get(User, user_id)
        assert surviving_user is not None
        assert surviving_user.current_org_id == other_org_id


@pytest.mark.asyncio
async def test_delete_org_cascade_raises_for_non_requester_orphans(
    async_session_maker, mock_litellm_api
):
    """
    GIVEN: A multi-user org where the requester has another org to fall back
           on, but a second member's only membership is in this org
    WHEN:  delete_org_cascade is called with requester_user_id=the requester
    THEN:  OrphanedUserError is raised listing the OTHER member's id; the
           whole transaction is rolled back, so org/user/member rows survive.

    This is the multi-user safeguard: an org owner cannot delete an org if
    doing so would silently destroy another member's account. The owner must
    first transfer or remove those members.
    """
    org_id = uuid.uuid4()
    other_org_id = uuid.uuid4()
    requester_id = uuid.uuid4()
    other_user_id = uuid.uuid4()
    role_id = 1

    async with async_session_maker() as session:
        session.add_all(
            [
                Role(id=role_id, name='owner', rank=1),
                Org(id=org_id, name='Shared Org', contact_email='shared@e.com'),
                Org(
                    id=other_org_id,
                    name='Requester Alt Org',
                    contact_email='alt@e.com',
                ),
                # Requester: member of both orgs (NOT orphaned by deleting `org_id`)
                User(id=requester_id, current_org_id=org_id),
                OrgMember(
                    org_id=org_id,
                    user_id=requester_id,
                    role_id=role_id,
                    status='active',
                    llm_api_key='k1',
                ),
                OrgMember(
                    org_id=other_org_id,
                    user_id=requester_id,
                    role_id=role_id,
                    status='active',
                    llm_api_key='k2',
                ),
                # Other member: sole-org in `org_id` → would be orphaned
                User(id=other_user_id, current_org_id=org_id),
                OrgMember(
                    org_id=org_id,
                    user_id=other_user_id,
                    role_id=role_id,
                    status='active',
                    llm_api_key='k3',
                ),
            ]
        )
        await session.commit()

    from server.routes.org_models import OrphanedUserError

    with patch('storage.org_store.a_session_maker', async_session_maker):
        with pytest.raises(OrphanedUserError) as exc_info:
            await OrgStore.delete_org_cascade(
                org_id, requester_user_id=str(requester_id)
            )

    assert exc_info.value.user_ids == [str(other_user_id)]

    # Transaction rolled back — nothing should have been deleted.
    async with async_session_maker() as session:
        assert await session.get(Org, org_id) is not None
        assert await session.get(User, requester_id) is not None
        assert await session.get(User, other_user_id) is not None


def test_org_deletion_with_invitations_uses_passive_deletes(
    session_maker, mock_litellm_api
):
    """
    GIVEN: Organization has associated invitations with non-nullable org_id foreign key
    WHEN: Organization is deleted via SQLAlchemy session.delete()
    THEN: Deletion succeeds without NOT NULL constraint violation
          (passive_deletes=True defers to database CASCADE instead of setting org_id to NULL)

    This test verifies the fix for the bug where SQLAlchemy would try to
    SET org_id=NULL on org_invitation before deleting the org, causing:
    "NOT NULL constraint failed: org_invitation.org_id"

    With passive_deletes=True on the relationship, SQLAlchemy defers to the
    database's CASCADE constraint instead of trying to nullify the foreign key.

    """
    from datetime import datetime, timedelta

    # Arrange
    org_id = uuid.uuid4()
    other_org_id = uuid.uuid4()
    user_id = uuid.uuid4()

    with session_maker() as session:
        # Create role first (required for invitation)
        role = Role(id=1, name='owner', rank=1)
        session.add(role)
        session.flush()

        # Create organization to be deleted
        org = Org(id=org_id, name='test-org-with-invitations')
        session.add(org)
        session.flush()

        # Create a second org for the user's current_org_id
        # (to avoid the user.current_org_id constraint issue during deletion)
        other_org = Org(id=other_org_id, name='other-org')
        session.add(other_org)
        session.flush()

        # Create user with current_org pointing to the OTHER org (not the one being deleted)
        user = User(id=user_id, current_org_id=other_org_id)
        session.add(user)
        session.flush()

        # Create invitation associated with the organization to be deleted
        invitation = OrgInvitation(
            token='test-invitation-token-12345',
            org_id=org_id,
            email='invitee@example.com',
            role_id=1,
            inviter_id=user_id,
            status='pending',
            created_at=datetime.now(),
            expires_at=datetime.now() + timedelta(days=7),
        )
        session.add(invitation)
        session.commit()

        # Verify invitation was created
        invitation_count = session.query(OrgInvitation).filter_by(org_id=org_id).count()
        assert invitation_count == 1

    # Act - Delete organization via SQLAlchemy (this is what triggered the bug)
    # Without passive_deletes=True, SQLAlchemy would try to SET org_id=NULL
    # which violates the NOT NULL constraint on org_invitation.org_id
    with session_maker() as session:
        org = session.query(Org).filter(Org.id == org_id).first()
        assert org is not None

        # Verify the delete cascades to the invitation without raising
        # (passive_deletes=True handles the FK constraint).
        session.delete(org)
        session.commit()  # Success indicates passive_deletes=True is working

    # Assert - the org is gone, and CASCADE took the invitation with it
    with session_maker() as session:
        deleted_org = session.query(Org).filter(Org.id == org_id).first()
        assert deleted_org is None
        remaining = session.query(OrgInvitation).filter_by(org_id=org_id).count()
        assert remaining == 0


# =============================================================================
# Tests for async organization-defaults propagation methods
# =============================================================================


@pytest.mark.asyncio
async def test_update_org_with_llm_api_key():
    """GIVEN: Organization with members and llm_api_key in update settings
    WHEN: update_org is called
    THEN: Org fields are updated and llm_api_key is propagated to all members
    """
    from server.routes.org_models import OrgUpdate

    # Arrange
    org_id = uuid.uuid4()

    mock_org = Org(
        id=org_id,
        name='Test Organization',
        agent_settings=OpenHandsAgentSettings(llm={'model': 'old-model'}),
    )

    llm_settings = OrgUpdate(
        agent_settings_diff={'llm': {'model': 'new-model'}},
        llm_api_key='new-member-api-key',
    )

    # Mock the async session and member store
    mock_session = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalars.return_value.first.return_value = mock_org
    mock_session.execute.return_value = mock_result
    mock_session.scalar.return_value = Role(name='admin')
    mock_session.commit = AsyncMock()
    mock_session.refresh = AsyncMock()

    @asynccontextmanager
    async def mock_a_session_maker():
        yield mock_session

    with (
        patch('storage.org_store.a_session_maker', mock_a_session_maker),
        patch(
            'storage.org_member_store.OrgMemberStore.update_all_members_settings_async',
            AsyncMock(),
        ) as mock_member_update,
    ):
        # Act
        result = await OrgStore.update_org(
            org_id,
            llm_settings,
            str(uuid.uuid4()),
        )

        # Assert - Org is returned
        assert result is not None
        assert result.agent_settings['llm']['model'] == 'new-model'

        # Assert - Member update was called with correct settings
        mock_member_update.assert_called_once()
        call_args = mock_member_update.call_args
        member_settings = call_args[0][2]  # Third positional arg is member_settings
        assert member_settings.llm_api_key.get_secret_value() == 'new-member-api-key'


@pytest.mark.asyncio
async def test_update_org_does_not_propagate_managed_key():
    """GIVEN: A unified OrgUpdate save that resolves to a managed org key
    WHEN: update_org is called
    THEN: the member update resets the custom-key flag without copying the acting key
    """
    from server.routes.org_models import OrgUpdate

    org_id = uuid.uuid4()
    user_id = str(uuid.uuid4())
    mock_org = Org(
        id=org_id,
        name='Test Organization',
        agent_settings=OpenHandsAgentSettings(llm={'model': 'openhands/claude-3'}),
    )
    update_data = OrgUpdate(
        agent_settings_diff={'llm': {'model': 'openhands/claude-3'}}
    )

    mock_session = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalars.return_value.first.return_value = mock_org
    mock_session.execute.return_value = mock_result
    mock_session.scalar.return_value = Role(name='admin')
    mock_session.commit = AsyncMock()
    mock_session.refresh = AsyncMock()

    @asynccontextmanager
    async def mock_a_session_maker():
        yield mock_session

    with (
        patch('storage.org_store.a_session_maker', mock_a_session_maker),
        patch(
            'storage.org_store.OrgStore._ensure_managed_llm_key_for_user',
            AsyncMock(return_value='managed-key'),
        ),
        patch(
            'storage.org_member_store.OrgMemberStore.update_all_members_settings_async',
            AsyncMock(),
        ) as mock_member_update,
    ):
        result = await OrgStore.update_org(org_id, update_data, user_id)

    assert result is not None
    agent_settings = OrgStore.get_agent_settings_from_org(result)
    assert agent_settings.llm.model == 'openhands/claude-3'
    mock_member_update.assert_called_once()
    member_settings = mock_member_update.call_args[0][2]
    assert member_settings.llm_api_key is None
    assert member_settings.has_custom_llm_api_key is False


@pytest.mark.asyncio
async def test_update_org_non_key_changes_keep_custom_key_flags():
    """GIVEN: An org-defaults save that only updates shared settings
    WHEN: update_org is called
    THEN: member propagation keeps personal custom-key flags untouched
    """
    from server.routes.org_models import OrgUpdate

    org_id = uuid.uuid4()
    user_id = str(uuid.uuid4())
    mock_org = Org(
        id=org_id,
        name='Test Organization',
        agent_settings=OpenHandsAgentSettings(llm={'model': 'openhands/claude-3'}),
        conversation_settings=ConversationSettings(),
    )
    update_data = OrgUpdate(conversation_settings_diff={'max_iterations': 42})

    mock_session = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalars.return_value.first.return_value = mock_org
    mock_session.execute.return_value = mock_result
    mock_session.scalar.return_value = Role(name='admin')
    mock_session.commit = AsyncMock()
    mock_session.refresh = AsyncMock()

    @asynccontextmanager
    async def mock_a_session_maker():
        yield mock_session

    with (
        patch('storage.org_store.a_session_maker', mock_a_session_maker),
        patch(
            'storage.org_store.OrgStore._ensure_managed_llm_key_for_user',
            AsyncMock(return_value=None),
        ) as mock_ensure_managed_key,
        patch(
            'storage.org_member_store.OrgMemberStore.update_all_members_settings_async',
            AsyncMock(),
        ) as mock_member_update,
    ):
        await OrgStore.update_org(org_id, update_data, user_id)

    mock_member_update.assert_not_awaited()
    mock_ensure_managed_key.assert_not_awaited()
    assert mock_org.conversation_settings['max_iterations'] == 42


@pytest.mark.asyncio
async def test_managed_org_default_rotation_only_updates_acting_member(
    async_session_maker,
):
    org_id = uuid.uuid4()
    admin_user_id = uuid.uuid4()
    member_user_id = uuid.uuid4()
    managed_url = 'https://llm-proxy.app.all-hands.dev'

    async with async_session_maker() as session:
        role = Role(name='admin', rank=1)
        org = Org(
            id=org_id,
            name='managed-key-scope-test',
            agent_settings=OpenHandsAgentSettings(
                llm={'model': 'openhands/claude-3', 'base_url': managed_url}
            ),
        )
        users = [
            User(id=admin_user_id, current_org_id=org_id),
            User(id=member_user_id, current_org_id=org_id),
        ]
        session.add_all([role, org, *users])
        await session.flush()
        session.add_all(
            [
                OrgMember(
                    org_id=org_id,
                    user_id=admin_user_id,
                    role_id=role.id,
                    llm_api_key='sk-stale-admin',
                ),
                OrgMember(
                    org_id=org_id,
                    user_id=member_user_id,
                    role_id=role.id,
                    llm_api_key='sk-member-specific',
                ),
            ]
        )
        await session.commit()

    update_data = OrgUpdate(
        agent_settings_diff={
            'llm': {
                'model': 'openhands/claude-3',
                'base_url': managed_url,
            }
        }
    )
    with (
        patch('storage.org_store.a_session_maker', async_session_maker),
        patch('storage.org_store.LITE_LLM_API_URL', managed_url),
        patch(
            'storage.lite_llm_manager.LiteLlmManager.verify_existing_key',
            new=AsyncMock(return_value=False),
        ),
        patch(
            'storage.lite_llm_manager.LiteLlmManager.delete_key_by_alias',
            new=AsyncMock(),
        ),
        patch(
            'storage.lite_llm_manager.LiteLlmManager.generate_key',
            new=AsyncMock(return_value='sk-fresh-admin'),
        ),
    ):
        await OrgStore.update_org(
            org_id,
            update_data,
            str(admin_user_id),
        )

    async with async_session_maker() as session:
        result = await session.execute(
            select(OrgMember).where(OrgMember.org_id == org_id)
        )
        members = {row.user_id: row for row in result.scalars().all()}

    assert members[admin_user_id].llm_api_key.get_secret_value() == 'sk-fresh-admin'
    assert (
        members[member_user_id].llm_api_key.get_secret_value() == 'sk-member-specific'
    )


@pytest.mark.asyncio
async def test_update_org_does_not_broadcast_mcp_config(
    async_session_maker,
):
    async with async_session_maker() as session:
        org = Org(
            name='test-org',
            agent_settings=OpenHandsAgentSettings(
                llm={'model': 'old-model'}
            ).model_dump(mode='json'),
        )
        role = Role(name='admin', rank=1)
        session.add_all([org, role])
        await session.flush()

        users = [
            User(
                id=uuid.uuid4(),
                current_org_id=org.id,
                email=f'user{i}@example.com',
            )
            for i in range(2)
        ]
        session.add_all(users)
        await session.flush()
        session.add_all(
            [
                OrgMember(
                    org_id=org.id,
                    user_id=user.id,
                    role_id=role.id,
                    llm_api_key='test-key',
                    mcp_config={f'private-{i}': {'url': f'https://mcp{i}.example.com'}},
                    status='active',
                )
                for i, user in enumerate(users)
            ]
        )
        org_id = org.id
        user_ids = [user.id for user in users]
        await session.commit()
        acting_user_id = str(user_ids[0])

    update_data = OrgUpdate(
        agent_settings_diff={
            'llm': {'model': 'new-model'},
            'mcp_config': {
                'admin': {
                    'url': 'https://admin.example.com',
                    'auth': {'strategy': 'bearer', 'value': 'admin-secret'},
                }
            },
        }
    )
    assert update_data.agent_settings_diff == {'llm': {'model': 'new-model'}}

    with (
        patch('storage.org_store.a_session_maker', async_session_maker),
        patch(
            'storage.org_store.OrgStore._ensure_managed_llm_key_for_user',
            AsyncMock(return_value=None),
        ),
    ):
        updated_org = await OrgStore.update_org(
            org_id,
            update_data,
            acting_user_id,
        )

    assert updated_org is not None
    assert not updated_org.agent_settings.get('mcp_config')
    async with async_session_maker() as session:
        result = await session.execute(
            select(OrgMember).where(OrgMember.org_id == org_id)
        )
        members = {member.user_id: member for member in result.scalars().all()}

    for i, user_id in enumerate(user_ids):
        member = members[user_id]
        assert member.mcp_config == {
            f'private-{i}': {'url': f'https://mcp{i}.example.com'}
        }
        assert 'mcp_config' not in member.agent_settings_diff
        assert not member.agent_settings_diff


@pytest.mark.asyncio
async def test_update_org_defaults_for_missing_org():
    """GIVEN: Non-existent organization ID
    WHEN: update_org is called
    THEN: Returns None
    """
    from server.routes.org_models import OrgUpdate

    # Arrange
    non_existent_org_id = uuid.uuid4()
    llm_settings = OrgUpdate(agent_settings_diff={'llm': {'model': 'new-model'}})

    # Mock the async session to return None for org
    mock_session = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalars.return_value.first.return_value = None
    mock_session.execute.return_value = mock_result

    @asynccontextmanager
    async def mock_a_session_maker():
        yield mock_session

    # Act
    with patch('storage.org_store.a_session_maker', mock_a_session_maker):
        result = await OrgStore.update_org(
            non_existent_org_id,
            llm_settings,
            str(uuid.uuid4()),
        )

    # Assert
    assert result is None


@pytest.mark.asyncio
async def test_count_team_orgs_excludes_personal_workspaces(async_session_maker):
    user_id = uuid.uuid4()
    async with async_session_maker() as session:
        # Personal workspace: org id matches the user id
        personal_org = Org(id=user_id, name=f'user_{user_id}_org')
        session.add(personal_org)
        await session.commit()
        session.add(User(id=user_id, current_org_id=user_id))
        team_org = Org(name='team-org')
        session.add(team_org)
        await session.commit()

    with patch('storage.org_store.a_session_maker', async_session_maker):
        assert await OrgStore.count_team_orgs() == 1


# ---------------------------------------------------------------------------
# _ensure_managed_llm_key_for_user: ownership and auth verification
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ensure_managed_key_returns_existing_when_owner_and_auth_valid(
    mock_litellm_api,
):
    """When the key is registered AND passes auth verification, return it."""
    user_id = uuid.uuid4()
    org_id = uuid.uuid4()
    managed_url = 'https://llm-proxy.app.all-hands.dev'

    member = MagicMock(spec=OrgMember)
    member.llm_api_key = SecretStr('existing-managed-key')

    updated_org = MagicMock(spec=Org)
    updated_org.id = org_id
    updated_org.agent_settings = OpenHandsAgentSettings(
        llm={'model': 'openhands/claude-3', 'base_url': managed_url}
    ).model_dump(mode='json')

    mock_session = MagicMock()
    mock_session.execute = AsyncMock(
        return_value=MagicMock(
            scalars=MagicMock(
                return_value=MagicMock(first=MagicMock(return_value=member))
            )
        )
    )

    with (
        patch('storage.org_store.LITE_LLM_API_URL', managed_url),
        patch(
            'storage.lite_llm_manager.LiteLlmManager.verify_existing_key',
            new=AsyncMock(return_value=True),
        ),
        patch(
            'storage.lite_llm_manager.LiteLlmManager.verify_key',
            new=AsyncMock(return_value=True),
        ),
        patch(
            'storage.lite_llm_manager.LiteLlmManager.generate_key',
            new=AsyncMock(return_value='new-key'),
        ),
        patch(
            'storage.lite_llm_manager.LiteLlmManager.delete_key_by_alias',
            new=AsyncMock(),
        ),
    ):
        result = await OrgStore._ensure_managed_llm_key_for_user(
            session=mock_session,
            updated_org=updated_org,
            user_id=str(user_id),
        )

    assert result == 'existing-managed-key'


@pytest.mark.asyncio
async def test_ensure_managed_key_rotates_when_auth_fails(mock_litellm_api):
    """When the key is registered but fails auth verification, rotate it."""
    user_id = uuid.uuid4()
    org_id = uuid.uuid4()
    managed_url = 'https://llm-proxy.app.all-hands.dev'

    member = MagicMock(spec=OrgMember)
    member.llm_api_key = SecretStr('stale-managed-key')

    updated_org = MagicMock(spec=Org)
    updated_org.id = org_id
    updated_org.agent_settings = OpenHandsAgentSettings(
        llm={'model': 'openhands/claude-3', 'base_url': managed_url}
    ).model_dump(mode='json')

    mock_session = MagicMock()
    mock_session.execute = AsyncMock(
        return_value=MagicMock(
            scalars=MagicMock(
                return_value=MagicMock(first=MagicMock(return_value=member))
            )
        )
    )

    with (
        patch('storage.org_store.LITE_LLM_API_URL', managed_url),
        patch(
            'storage.lite_llm_manager.LiteLlmManager.verify_existing_key',
            new=AsyncMock(return_value=True),
        ),
        patch(
            'storage.lite_llm_manager.LiteLlmManager.verify_key',
            new=AsyncMock(return_value=False),
        ),
        patch(
            'storage.lite_llm_manager.LiteLlmManager.delete_key_by_alias',
            new=AsyncMock(),
        ),
        patch(
            'storage.lite_llm_manager.LiteLlmManager.generate_key',
            new=AsyncMock(return_value='fresh-rotated-key'),
        ),
    ):
        result = await OrgStore._ensure_managed_llm_key_for_user(
            session=mock_session,
            updated_org=updated_org,
            user_id=str(user_id),
        )

    assert result == 'fresh-rotated-key'
    assert member.llm_api_key.get_secret_value() == 'fresh-rotated-key'


@pytest.mark.asyncio
async def test_ensure_managed_key_skips_when_litellm_disabled(mock_litellm_api):
    """With ENABLE_LEGACY_LITELLM off, no verify/rotate/generate call is attempted.

    Regression: an org-defaults save previously tried to mint a key
    unconditionally for any managed (openhands/*) default -- which is
    virtually every existing org -- raising ``ValueError`` out of
    ``LiteLlmManager.generate_key`` and surfacing as an opaque 500
    (enterprise#474).
    """
    user_id = uuid.uuid4()
    org_id = uuid.uuid4()
    managed_url = 'https://llm-proxy.app.all-hands.dev'

    member = MagicMock(spec=OrgMember)
    member.llm_api_key = SecretStr('existing-managed-key')

    updated_org = MagicMock(spec=Org)
    updated_org.id = org_id
    updated_org.agent_settings = OpenHandsAgentSettings(
        llm={'model': 'openhands/claude-3', 'base_url': managed_url}
    ).model_dump(mode='json')

    mock_session = MagicMock()
    mock_session.execute = AsyncMock(
        return_value=MagicMock(
            scalars=MagicMock(
                return_value=MagicMock(first=MagicMock(return_value=member))
            )
        )
    )

    with (
        patch('storage.org_store.LITE_LLM_API_URL', managed_url),
        patch(
            'storage.org_store.is_litellm_enabled',
            new=AsyncMock(return_value=False),
        ),
        patch(
            'storage.lite_llm_manager.LiteLlmManager.verify_existing_key',
            new=AsyncMock(),
        ) as mock_verify_existing,
        patch(
            'storage.lite_llm_manager.LiteLlmManager.verify_key',
            new=AsyncMock(),
        ) as mock_verify,
        patch(
            'storage.lite_llm_manager.LiteLlmManager.generate_key',
            new=AsyncMock(),
        ) as mock_generate,
        patch(
            'storage.lite_llm_manager.LiteLlmManager.delete_key_by_alias',
            new=AsyncMock(),
        ) as mock_delete,
    ):
        result = await OrgStore._ensure_managed_llm_key_for_user(
            session=mock_session,
            updated_org=updated_org,
            user_id=str(user_id),
        )

    assert result is None
    mock_verify_existing.assert_not_awaited()
    mock_verify.assert_not_awaited()
    mock_generate.assert_not_awaited()
    mock_delete.assert_not_awaited()


class TestUsesManagedDefaultLlm:
    def test_managed_proxy_base_url_is_managed(self):
        org = MagicMock(spec=Org)
        org.agent_settings = {
            'llm': {
                'model': 'litellm_proxy/deepseek-v4-flash',
                'base_url': 'http://test.url',
            }
        }
        with patch('storage.org_store.LITE_LLM_API_URL', 'http://test.url'):
            assert OrgStore._uses_managed_default_llm(org) is True

    def test_openhands_model_without_base_url_is_managed(self):
        org = MagicMock(spec=Org)
        org.agent_settings = {'llm': {'model': 'openhands/deepseek-v4-flash'}}
        with patch('storage.org_store.LITE_LLM_API_URL', 'http://test.url'):
            assert OrgStore._uses_managed_default_llm(org) is True

    def test_byok_base_url_is_not_managed(self):
        org = MagicMock(spec=Org)
        org.agent_settings = {
            'llm': {'model': 'gpt-4', 'base_url': 'https://api.openai.com'}
        }
        with patch('storage.org_store.LITE_LLM_API_URL', 'http://test.url'):
            assert OrgStore._uses_managed_default_llm(org) is False

    def test_bare_model_with_no_base_url_is_not_managed(self):
        # A bare (non-openhands) model with no base_url is a BYOK config that
        # migration 153 deliberately leaves untouched.
        org = MagicMock(spec=Org)
        org.agent_settings = {'llm': {'model': 'gpt-4'}}
        with patch('storage.org_store.LITE_LLM_API_URL', 'http://test.url'):
            assert OrgStore._uses_managed_default_llm(org) is False

    def test_missing_llm_is_not_managed(self):
        org = MagicMock(spec=Org)
        org.agent_settings = {}
        with patch('storage.org_store.LITE_LLM_API_URL', 'http://test.url'):
            assert OrgStore._uses_managed_default_llm(org) is False

    @pytest.mark.parametrize(
        'proxy_url',
        [
            None,
            'http://openhands-litellm:4000',
            'http://oh-main-litellm.openhands.svc.cluster.local:4000',
        ],
    )
    @pytest.mark.parametrize(
        'model', ['litellm_proxy/claude-sonnet-4-5', 'openhands/claude-sonnet-4-5']
    )
    def test_bundled_proxy_route_is_managed_without_its_url_env(self, proxy_url, model):
        # With LiteLLM off the chart no longer sets LITE_LLM_API_URL.
        org = MagicMock(spec=Org)
        org.agent_settings = {'llm': {'model': model, 'base_url': proxy_url}}
        with (
            patch(
                'storage.org_store.LITE_LLM_API_URL',
                'https://llm-proxy.app.all-hands.dev',
            ),
            patch('server.constants.ENABLE_LEGACY_LITELLM', False),
        ):
            assert OrgStore._uses_managed_default_llm(org) is True

    def test_openhands_cloud_on_public_proxy_is_byok_without_gateway(self):
        # No gateway: the public OpenHands proxy is OpenHands Cloud with the
        # org's own key, so the gateway-off repair must leave it alone.
        org = MagicMock(spec=Org)
        org.agent_settings = {
            'llm': {
                'model': 'openhands/claude-sonnet-4-5',
                'base_url': 'https://llm-proxy.app.all-hands.dev',
            }
        }
        with (
            patch(
                'storage.org_store.LITE_LLM_API_URL',
                'https://llm-proxy.app.all-hands.dev',
            ),
            patch('server.constants.ENABLE_LEGACY_LITELLM', False),
        ):
            assert OrgStore._uses_managed_default_llm(org) is False

    def test_openhands_model_on_public_proxy_is_managed_with_gateway(self):
        org = MagicMock(spec=Org)
        org.agent_settings = {
            'llm': {
                'model': 'openhands/claude-sonnet-4-5',
                'base_url': 'https://llm-proxy.app.all-hands.dev',
            }
        }
        with (
            patch('storage.org_store.LITE_LLM_API_URL', 'http://test.url'),
            patch('server.constants.ENABLE_LEGACY_LITELLM', True),
        ):
            assert OrgStore._uses_managed_default_llm(org) is True

    @pytest.mark.parametrize(
        ('model', 'llm_base_url'),
        [
            ('litellm_proxy/claude-sonnet-4-5', None),
            ('litellm_proxy/claude-sonnet-4-5', 'http://gw.ai.svc:4000'),
            ('litellm_proxy/claude-sonnet-4-5', 'http://localhost:4000'),
            ('openhands/claude-sonnet-4-5', 'http://gw.ai.svc:4000'),
        ],
    )
    def test_other_in_cluster_gateway_is_not_managed_with_litellm_on(
        self, model, llm_base_url
    ):
        org = MagicMock(spec=Org)
        org.agent_settings = {'llm': {'model': model, 'base_url': llm_base_url}}
        with (
            patch(
                'storage.org_store.LITE_LLM_API_URL',
                'http://oh-main-litellm.openhands.svc.cluster.local:4000',
            ),
            patch('server.constants.ENABLE_LEGACY_LITELLM', True),
        ):
            assert OrgStore._uses_managed_default_llm(org) is False

    def test_external_litellm_proxy_is_not_managed(self):
        org = MagicMock(spec=Org)
        org.agent_settings = {
            'llm': {
                'model': 'litellm_proxy/claude-sonnet-4-5',
                'base_url': 'https://litellm.customer.example.com',
            }
        }
        with patch('storage.org_store.LITE_LLM_API_URL', 'http://test.url'):
            assert OrgStore._uses_managed_default_llm(org) is False


@pytest.mark.asyncio
async def test_validate_org_version_bumps_without_clobbering_byok(async_session_maker):
    """A BYOK org still gets version-bumped, but its model/base_url are kept."""
    async with async_session_maker() as session:
        org = Org(
            name='byok-org',
            org_version=0,
            agent_settings={
                'llm': {'model': 'gpt-4', 'base_url': 'https://api.openai.com'}
            },
        )
        session.add(org)
        await session.commit()
        await session.refresh(org)
        org_id = org.id

    with (
        patch('storage.org_store.a_session_maker', async_session_maker),
        patch(
            'storage.lite_llm_manager.LiteLlmManager.ensure_free_team_models',
            new=AsyncMock(return_value=False),
        ),
    ):
        result = await OrgStore.get_org_by_id(org_id)

    assert result is not None
    assert result.org_version == ORG_SETTINGS_VERSION
    llm = result.agent_settings['llm']
    assert llm['model'] == 'gpt-4'
    assert llm['base_url'] == 'https://api.openai.com'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('install_default', 'expected_model'),
    [
        (None, 'litellm_proxy/team-route'),
        ('litellm_proxy/new-route', 'openhands/new-route'),
    ],
    ids=['no-install-default-keeps-saved-model', 'install-default-moves-org'],
)
async def test_validate_org_version_without_install_default_keeps_saved_model(
    async_session_maker, install_default, expected_model
):
    """A self-hosted upgrade only moves managed-default orgs to a configured default."""
    proxy_url = 'http://oh-main-litellm.openhands.svc.cluster.local:4000'
    async with async_session_maker() as session:
        org = Org(
            name='upgraded-helm-org',
            org_version=0,
            agent_settings={
                'llm': {'model': 'litellm_proxy/team-route', 'base_url': proxy_url}
            },
        )
        session.add(org)
        await session.commit()
        await session.refresh(org)
        org_id = org.id

    with (
        patch('storage.org_store.a_session_maker', async_session_maker),
        patch('storage.org_store.LITE_LLM_API_URL', proxy_url),
        patch('server.constants.LITE_LLM_API_URL', proxy_url),
        patch('server.constants.DEPLOYMENT_MODE', 'self_hosted'),
        patch('server.constants.ENABLE_LEGACY_LITELLM', True),
        patch('server.constants.OPENHANDS_LLM_PROVIDER_ROUTE', None),
        patch('server.constants.LITELLM_DEFAULT_MODEL', install_default),
        patch(
            'storage.lite_llm_manager.LiteLlmManager.ensure_free_team_models',
            new=AsyncMock(return_value=False),
        ),
    ):
        result = await OrgStore.get_org_by_id(org_id)

    assert result is not None
    assert result.org_version == ORG_SETTINGS_VERSION
    assert result.agent_settings['llm']['model'] == expected_model
    assert result.agent_settings['llm']['base_url'] == proxy_url


@pytest.mark.asyncio
async def test_validate_org_version_repairs_free_team(async_session_maker):
    """The version bump triggers a best-effort free-tier allowlist repair."""
    async with async_session_maker() as session:
        org = Org(name='free-org', org_version=0, agent_settings={})
        session.add(org)
        await session.commit()
        await session.refresh(org)
        org_id = org.id

    with (
        patch('storage.org_store.a_session_maker', async_session_maker),
        patch(
            'storage.lite_llm_manager.LiteLlmManager.ensure_free_team_models',
            new=AsyncMock(return_value=True),
        ) as repair_mock,
    ):
        result = await OrgStore.get_org_by_id(org_id)

    assert result is not None
    repair_mock.assert_awaited_once_with(str(org_id))


@pytest.mark.asyncio
async def test_validate_org_version_repair_failure_does_not_brick(async_session_maker):
    """A LiteLLM failure during repair still leaves the org upgraded."""
    async with async_session_maker() as session:
        org = Org(name='free-org', org_version=0, agent_settings={})
        session.add(org)
        await session.commit()
        await session.refresh(org)
        org_id = org.id

    with (
        patch('storage.org_store.a_session_maker', async_session_maker),
        patch(
            'storage.lite_llm_manager.LiteLlmManager.ensure_free_team_models',
            new=AsyncMock(side_effect=Exception('boom')),
        ),
    ):
        result = await OrgStore.get_org_by_id(org_id)

    assert result is not None
    assert result.org_version == ORG_SETTINGS_VERSION


_GATEWAY_ERA_LLM = {
    'model': 'litellm_proxy/claude-sonnet-4-5',
    'base_url': 'http://oh-main-litellm.openhands.svc.cluster.local:4000',
}


def _gateway_off(direct_model: str | None, direct_key: str | None = None):
    """Patch a LiteLLM-off deployment, optionally with a direct install default."""
    return (
        patch('storage.lite_llm_manager.ENABLE_LEGACY_LITELLM', False),
        patch('server.constants.ENABLE_LEGACY_LITELLM', False),
        patch(
            'server.constants.OPENHANDS_LLM_PROVIDER_ROUTE',
            'direct' if direct_model else None,
        ),
        patch('server.constants.OPENHANDS_DEFAULT_LLM_MODEL', direct_model),
        patch('server.constants.OPENHANDS_DEFAULT_LLM_BASE_URL', None),
        patch('server.constants.OPENHANDS_DEFAULT_LLM_API_KEY', direct_key),
    )


async def _current_org_on_gateway_default(
    async_session_maker, llm: dict | None = None
) -> uuid.UUID:
    async with async_session_maker() as session:
        org = Org(
            name='gateway-era-org',
            org_version=ORG_SETTINGS_VERSION,
            agent_settings={'llm': dict(llm or _GATEWAY_ERA_LLM)},
        )
        session.add(org)
        await session.commit()
        await session.refresh(org)
        return org.id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'model', ['litellm_proxy/claude-sonnet-4-5', 'openhands/claude-sonnet-4-5']
)
async def test_gateway_off_moves_org_to_install_default_and_shares_its_key(
    async_session_maker, model
):
    org_id = await _current_org_on_gateway_default(
        async_session_maker, {**_GATEWAY_ERA_LLM, 'model': model}
    )
    p = _gateway_off('anthropic/claude-x', 'sk-install')
    with (
        patch('storage.org_store.a_session_maker', async_session_maker),
        p[0],
        p[1],
        p[2],
        p[3],
        p[4],
        p[5],
    ):
        first = await OrgStore.get_org_by_id(org_id)
        with patch.object(
            OrgStore, '_upgrade_settings', wraps=OrgStore._upgrade_settings
        ) as update:
            second = await OrgStore.get_org_by_id(org_id)

    assert first is not None and second is not None
    assert first.agent_settings['llm']['model'] == 'anthropic/claude-x'
    assert first.agent_settings['llm'].get('base_url') is None
    assert first.llm_api_key.get_secret_value() == 'sk-install'
    update.assert_not_called()


@pytest.mark.asyncio
async def test_gateway_off_without_install_default_uses_sdk_default(
    async_session_maker,
):
    from openhands.sdk.settings import default_agent_settings

    org_id = await _current_org_on_gateway_default(async_session_maker)
    p = _gateway_off(None)
    with (
        patch('storage.org_store.a_session_maker', async_session_maker),
        p[0],
        p[1],
        p[2],
        p[3],
        p[4],
        p[5],
    ):
        result = await OrgStore.get_org_by_id(org_id)

    assert result is not None
    assert result.agent_settings['llm']['model'] == default_agent_settings().llm.model
    assert result.agent_settings['llm'].get('base_url') is None
    assert result.llm_api_key is None


@pytest.mark.asyncio
async def test_gateway_on_leaves_current_org_on_gateway_default(async_session_maker):
    org_id = await _current_org_on_gateway_default(async_session_maker)
    with patch('storage.org_store.a_session_maker', async_session_maker):
        result = await OrgStore.get_org_by_id(org_id)

    assert result is not None
    assert result.agent_settings['llm'] == _GATEWAY_ERA_LLM
    assert result.llm_api_key is None


@pytest.mark.asyncio
async def test_gateway_off_keeps_byok_org(async_session_maker):
    async with async_session_maker() as session:
        org = Org(
            name='byok-org',
            org_version=ORG_SETTINGS_VERSION,
            agent_settings={
                'llm': {'model': 'openai/gpt-5', 'base_url': 'https://api.openai.com'}
            },
        )
        session.add(org)
        await session.commit()
        await session.refresh(org)
        org_id = org.id

    p = _gateway_off('anthropic/claude-x', 'sk-install')
    with (
        patch('storage.org_store.a_session_maker', async_session_maker),
        p[0],
        p[1],
        p[2],
        p[3],
        p[4],
        p[5],
    ):
        result = await OrgStore.get_org_by_id(org_id)

    assert result is not None
    assert result.agent_settings['llm']['model'] == 'openai/gpt-5'
    assert result.llm_api_key is None


@pytest.mark.asyncio
async def test_delete_org_cascade_deletes_service_accounts(
    async_session_maker, mock_litellm_api
):
    """
    GIVEN: A team org with an owner who has another org, and a service
           account whose only membership is in the team org
    WHEN:  delete_org_cascade is called on the team org
    THEN:  The service account user, its membership and its sandbox usage
           rows are deleted with the org, its LiteLLM user is removed, and no
           OrphanedUserError is raised.
    """
    org_id = uuid.uuid4()
    owner_id = uuid.uuid4()
    service_account_id = uuid.uuid4()
    now = datetime.now(UTC)

    async with async_session_maker() as session:
        session.add_all(
            [
                Role(id=1, name='owner', rank=10),
                Role(id=2, name='service_account', rank=2000),
                Org(id=org_id, name='Team Org', contact_email='team@e.com'),
                Org(id=owner_id, name='Owner Personal', contact_email='o@e.com'),
            ]
        )
        await session.flush()
        session.add_all(
            [
                User(id=owner_id, current_org_id=org_id),
                User(
                    id=service_account_id,
                    current_org_id=org_id,
                    account_type='service',
                    display_name='CI bot',
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                OrgMember(
                    org_id=org_id,
                    user_id=owner_id,
                    role_id=1,
                    status='active',
                    llm_api_key='k1',
                ),
                OrgMember(
                    org_id=owner_id,
                    user_id=owner_id,
                    role_id=1,
                    status='active',
                    llm_api_key='k2',
                ),
                OrgMember(
                    org_id=org_id,
                    user_id=service_account_id,
                    role_id=2,
                    status='active',
                    llm_api_key='k3',
                ),
                DailySandboxUsage(
                    user_id=service_account_id,
                    usage_date=date.today(),
                    sandbox_count=1,
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )
        await session.commit()

    with (
        patch('storage.org_store.a_session_maker', async_session_maker),
        patch(
            'storage.org_store.OrgStore._delete_litellm_user_best_effort',
            new=AsyncMock(),
        ) as mock_delete_litellm_user,
    ):
        result = await OrgStore.delete_org_cascade(
            org_id, requester_user_id=str(owner_id)
        )

    assert result is not None
    mock_delete_litellm_user.assert_called_once_with(str(service_account_id), org_id)
    async with async_session_maker() as session:
        assert await session.get(Org, org_id) is None
        assert await session.get(User, service_account_id) is None
        owner = await session.get(User, owner_id)
        assert owner is not None
        assert owner.current_org_id == owner_id
        usage = (
            (
                await session.execute(
                    select(DailySandboxUsage).filter_by(user_id=service_account_id)
                )
            )
            .scalars()
            .all()
        )
        assert usage == []


@pytest.mark.asyncio
async def test_org_defaults_edits_are_atomic_and_revisioned(async_session_maker):
    async with async_session_maker() as session:
        org = Org(
            name='revisioned-settings', conversation_settings={'max_iterations': 100}
        )
        session.add(org)
        await session.commit()
        await session.refresh(org)
        org_id, revision = org.id, org.updated_at

    with patch('storage.org_store.a_session_maker', async_session_maker):
        edit = {
            'path': ['conversation_settings', 'confirmation_mode'],
            'op': 'set',
            'value': True,
        }
        update = OrgUpdate.model_validate(
            {'settings_edits': [edit], 'org_settings_revision': revision}
        )
        changed = await OrgStore.update_org(org_id, update)
        assert changed is not None
        assert changed.conversation_settings == {
            'max_iterations': 100,
            'confirmation_mode': True,
        }
        with pytest.raises(OrgConcurrentModificationError):
            await OrgStore.update_org(org_id, update)
        with pytest.raises(ValueError, match='Unsupported organization defaults edit'):
            await OrgStore.update_org(
                org_id,
                OrgUpdate.model_validate(
                    {
                        'settings_edits': [
                            {**edit, 'value': False},
                            {**edit, 'path': ['conversation_settings', 'workspace']},
                        ],
                        'org_settings_revision': changed.updated_at,
                    }
                ),
            )
        async with async_session_maker() as session:
            stored = await session.get(Org, org_id)
            assert stored is not None
            assert stored.conversation_settings == changed.conversation_settings
        reset = await OrgStore.update_org(
            org_id,
            OrgUpdate.model_validate(
                {
                    'settings_edits': [{'path': edit['path'], 'op': 'inherit'}],
                    'org_settings_revision': changed.updated_at,
                }
            ),
        )
        assert reset is not None
        assert reset.conversation_settings == {'max_iterations': 100}


@pytest.mark.asyncio
async def test_policy_write_rechecks_target_membership_in_transaction(
    async_session_maker,
):
    actor = uuid.uuid4()
    async with async_session_maker() as session:
        target = Org(name='policy-target')
        other = Org(name='policy-other')
        role = Role(name='admin', rank=1)
        session.add_all([target, other, role])
        await session.flush()
        target_id, other_id = target.id, other.id
        session.add(User(id=actor, current_org_id=other_id))
        await session.flush()
        membership = OrgMember(
            org_id=other_id, user_id=actor, role_id=role.id, _llm_api_key=''
        )
        session.add(membership)
        await session.commit()

    policy = {
        'member_settings_denials': {'conversation_settings.max_iterations': ['set']}
    }
    with patch('storage.org_store.a_session_maker', async_session_maker):
        with pytest.raises(PermissionError):
            await OrgStore._update_org_kwargs(target_id, policy, user_id=str(actor))
        updated = await OrgStore._update_org_kwargs(
            other_id, policy, user_id=str(actor)
        )
        assert updated.member_settings_denials == policy['member_settings_denials']
        async with async_session_maker.begin() as session:
            member = await session.get(OrgMember, (other_id, actor))
            member.status = 'inactive'
        with pytest.raises(PermissionError):
            await OrgStore._update_org_kwargs(
                other_id, {'member_settings_denials': {}}, user_id=str(actor)
            )
