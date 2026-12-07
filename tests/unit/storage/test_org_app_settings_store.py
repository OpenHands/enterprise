"""
Unit tests for OrgAppSettingsStore.

Tests the async database operations for organization app settings.
"""

import uuid

import pytest

from openhands.app_server.settings.settings_models import MarketplaceRegistration
from server.routes.org_models import (
    OrgAppSettingsUpdate,
    OrgConcurrentModificationError,
)
from storage.org import Org
from storage.org_app_settings_store import OrgAppSettingsStore
from storage.user import User


@pytest.mark.asyncio
async def test_get_current_org_by_user_id_success(async_session_maker):
    """
    GIVEN: A user exists with a current organization
    WHEN: get_current_org_by_user_id is called with the user's ID
    THEN: The organization is returned with correct data
    """
    # Arrange
    async with async_session_maker() as session:
        org = Org(
            name='test-org',
            enable_proactive_conversation_starters=True,
            max_budget_per_task=25.0,
        )
        session.add(org)
        await session.flush()

        user = User(
            id=uuid.uuid4(),
            current_org_id=org.id,
        )
        session.add(user)
        await session.commit()
        user_id = str(user.id)

        # Act
        store = OrgAppSettingsStore(db_session=session)
        result = await store.get_current_org_by_user_id(user_id)

    # Assert
    assert result is not None
    assert result.name == 'test-org'
    assert result.enable_proactive_conversation_starters is True
    assert result.max_budget_per_task == 25.0


@pytest.mark.asyncio
async def test_get_current_org_by_user_id_user_not_found(async_session_maker):
    """
    GIVEN: A user does not exist in the database
    WHEN: get_current_org_by_user_id is called with a non-existent ID
    THEN: None is returned
    """
    # Arrange
    non_existent_id = str(uuid.uuid4())

    # Act
    async with async_session_maker() as session:
        store = OrgAppSettingsStore(db_session=session)
        result = await store.get_current_org_by_user_id(non_existent_id)

    # Assert
    assert result is None


@pytest.mark.asyncio
async def test_update_org_app_settings_success(async_session_maker):
    """
    GIVEN: An organization exists in the database
    WHEN: update_org_app_settings is called with new values
    THEN: The organization's settings are updated and returned
    """
    # Arrange
    async with async_session_maker() as session:
        org = Org(
            name='test-org',
            enable_proactive_conversation_starters=True,
            max_budget_per_task=10.0,
        )
        session.add(org)
        await session.commit()
        org_id = org.id

        update_data = OrgAppSettingsUpdate(
            enable_proactive_conversation_starters=False,
            max_budget_per_task=50.0,
        )

        # Act
        store = OrgAppSettingsStore(db_session=session)
        result = await store.update_org_app_settings(org_id, update_data)

    # Assert
    assert result is not None
    assert result.enable_proactive_conversation_starters is False
    assert result.max_budget_per_task == 50.0


@pytest.mark.asyncio
async def test_update_org_app_settings_partial(async_session_maker):
    """
    GIVEN: An organization exists with existing settings
    WHEN: update_org_app_settings is called with only some fields
    THEN: Only the provided fields are updated, others remain unchanged
    """
    # Arrange
    async with async_session_maker() as session:
        org = Org(
            name='test-org',
            enable_proactive_conversation_starters=True,
            max_budget_per_task=10.0,
        )
        session.add(org)
        await session.commit()
        org_id = org.id

        # Only update max_budget_per_task
        update_data = OrgAppSettingsUpdate(max_budget_per_task=100.0)

        # Act
        store = OrgAppSettingsStore(db_session=session)
        result = await store.update_org_app_settings(org_id, update_data)

    # Assert
    assert result is not None
    assert result.max_budget_per_task == 100.0
    assert result.enable_proactive_conversation_starters is True  # Unchanged


@pytest.mark.asyncio
async def test_update_org_app_settings_org_not_found(async_session_maker):
    """
    GIVEN: An organization does not exist in the database
    WHEN: update_org_app_settings is called
    THEN: None is returned
    """
    # Arrange
    non_existent_id = uuid.uuid4()
    update_data = OrgAppSettingsUpdate(enable_proactive_conversation_starters=False)

    # Act
    async with async_session_maker() as session:
        store = OrgAppSettingsStore(db_session=session)
        result = await store.update_org_app_settings(non_existent_id, update_data)

    # Assert
    assert result is None


# Optimistic Locking Tests (proper conflict detection)


@pytest.mark.asyncio
async def test_update_succeeds_when_last_known_updated_at_matches(async_session_maker):
    """
    GIVEN: An organization exists with updated_at timestamp
    WHEN: update_org_app_settings is called with matching last_known_updated_at
    THEN: The update succeeds and updated_at changes
    """
    # Arrange
    async with async_session_maker() as session:
        org = Org(
            name='test-org',
            enable_proactive_conversation_starters=True,
            max_budget_per_task=10.0,
        )
        session.add(org)
        await session.commit()
        await session.refresh(org)

        original_updated_at = org.updated_at
        org_id = org.id

        # Small delay to ensure timestamp differs
        await session.commit()

        update_data = OrgAppSettingsUpdate(
            enable_proactive_conversation_starters=False,
            last_known_updated_at=original_updated_at,
        )

        # Act
        store = OrgAppSettingsStore(db_session=session)
        result = await store.update_org_app_settings(org_id, update_data)

    # Assert
    assert result is not None
    assert result.enable_proactive_conversation_starters is False
    assert result.updated_at > original_updated_at


@pytest.mark.asyncio
async def test_update_succeeds_without_last_known_updated_at(async_session_maker):
    """
    GIVEN: An organization exists
    WHEN: update_org_app_settings is called without last_known_updated_at
    THEN: The update succeeds (backward compatibility - no lock check)
    """
    # Arrange
    async with async_session_maker() as session:
        org = Org(
            name='test-org',
            enable_proactive_conversation_starters=True,
            max_budget_per_task=10.0,
        )
        session.add(org)
        await session.commit()
        org_id = org.id

        update_data = OrgAppSettingsUpdate(
            enable_proactive_conversation_starters=False,
            last_known_updated_at=None,  # No lock check
        )

        # Act
        store = OrgAppSettingsStore(db_session=session)
        result = await store.update_org_app_settings(org_id, update_data)

    # Assert
    assert result is not None
    assert result.enable_proactive_conversation_starters is False


@pytest.mark.asyncio
async def test_update_raises_conflict_when_stale_last_known_updated_at(
    async_session_maker,
):
    """
    GIVEN: An organization exists and another request modified it
    WHEN: update_org_app_settings is called with stale last_known_updated_at
    THEN: OrgConcurrentModificationError is raised
    """
    from server.routes.org_models import OrgConcurrentModificationError

    # Arrange
    async with async_session_maker() as session:
        org = Org(
            name='test-org',
            enable_proactive_conversation_starters=True,
            max_budget_per_task=10.0,
        )
        session.add(org)
        await session.commit()
        await session.refresh(org)

        # Record the original updated_at (simulating what client read)
        stale_updated_at = org.updated_at
        org_id = org.id

        # Simulate another request modifying the org
        org.name = 'modified-by-another-request'
        await session.commit()
        await session.refresh(org)

        # Now org.updated_at is newer than stale_updated_at

        update_data = OrgAppSettingsUpdate(
            enable_proactive_conversation_starters=False,
            last_known_updated_at=stale_updated_at,  # Stale - should raise conflict
        )

        # Act & Assert
        store = OrgAppSettingsStore(db_session=session)
        with pytest.raises(OrgConcurrentModificationError) as exc_info:
            await store.update_org_app_settings(org_id, update_data)

        # Verify error details
        assert exc_info.value.org_id == str(org_id)
        # The expected_version should be the stale timestamp (what the client sent)
        # Both should be equal to stale_updated_at (normalize timezone for comparison)
        assert exc_info.value.expected_version.replace(
            tzinfo=None
        ) == stale_updated_at.replace(tzinfo=None)
        # The actual_version should be different (current DB state after modification)
        assert exc_info.value.actual_version.replace(
            tzinfo=None
        ) != stale_updated_at.replace(tzinfo=None)


@pytest.mark.asyncio
async def test_optimistic_lock_with_timezone_aware_dates(async_session_maker):
    """
    GIVEN: An organization exists with timezone-aware updated_at
    WHEN: update_org_app_settings is called with timezone-naive last_known_updated_at
    THEN: The update succeeds (timezone-naive dates are converted to UTC for comparison)
    """
    # Arrange
    async with async_session_maker() as session:
        org = Org(
            name='test-org',
            enable_proactive_conversation_starters=True,
            max_budget_per_task=10.0,
        )
        session.add(org)
        await session.commit()
        await session.refresh(org)

        original_updated_at = org.updated_at
        org_id = org.id

        # Create a naive datetime (no timezone info) - same instant
        naive_updated_at = original_updated_at.replace(tzinfo=None)

        update_data = OrgAppSettingsUpdate(
            enable_proactive_conversation_starters=False,
            last_known_updated_at=naive_updated_at,
        )

        # Act
        store = OrgAppSettingsStore(db_session=session)
        result = await store.update_org_app_settings(org_id, update_data)

    # Assert
    assert result is not None
    assert result.enable_proactive_conversation_starters is False


@pytest.mark.asyncio
async def test_update_persists_marketplaces_with_org_scope(async_session_maker):
    """
    GIVEN: An organization exists
    WHEN: update_org_app_settings persists marketplaces
    THEN: They are stored as JSON with scope forced to 'org'
    """
    # Arrange
    async with async_session_maker() as session:
        org = Org(name='test-org')
        session.add(org)
        await session.commit()
        org_id = org.id

        update_data = OrgAppSettingsUpdate(
            registered_marketplaces=[
                MarketplaceRegistration(
                    name='team', source='github:o/team', auto_load=True
                ),
            ]
        )

        # Act
        store = OrgAppSettingsStore(db_session=session)
        result = await store.update_org_app_settings(org_id, update_data)

    # Assert
    assert result is not None
    assert len(result.registered_marketplaces) == 1
    stored = result.registered_marketplaces[0]
    assert stored['name'] == 'team'
    assert stored['scope'] == 'org'
    assert stored['auto_load'] is True


@pytest.mark.asyncio
async def test_update_rejects_duplicate_marketplace_names(async_session_maker):
    """
    GIVEN: An organization exists
    WHEN: update_org_app_settings is given marketplaces with duplicate names
    THEN: A ValueError is raised before persisting
    """
    # Arrange
    async with async_session_maker() as session:
        org = Org(name='test-org')
        session.add(org)
        await session.commit()
        org_id = org.id

        update_data = OrgAppSettingsUpdate(
            registered_marketplaces=[
                MarketplaceRegistration(name='dup', source='github:o/a'),
                MarketplaceRegistration(name='dup', source='github:o/b'),
            ]
        )

        # Act & Assert
        store = OrgAppSettingsStore(db_session=session)
        with pytest.raises(ValueError, match='Duplicate marketplace name'):
            await store.update_org_app_settings(org_id, update_data)


@pytest.mark.asyncio
async def test_update_merges_agent_settings_diff_into_org_defaults(async_session_maker):
    """
    GIVEN: An organization whose agent defaults are the openhands harness
    WHEN: update_org_app_settings applies an agent_settings_diff
    THEN: The diff is merged into org.agent_settings via the SDK merge, which
        swaps the whole variant on an agent_kind change instead of blending the
        two harnesses' keys together
    """
    # Arrange
    async with async_session_maker() as session:
        org = Org(
            name='test-org',
            agent_settings={
                'agent_kind': 'openhands',
                'agent': 'CodeActAgent',
                'llm': {'model': 'openhands/claude-sonnet-4-5'},
            },
        )
        session.add(org)
        await session.commit()
        org_id = org.id

        update_data = OrgAppSettingsUpdate(
            agent_settings_diff={'agent_kind': 'acp', 'acp_server': 'codex'}
        )

        # Act
        store = OrgAppSettingsStore(db_session=session)
        result = await store.update_org_app_settings(org_id, update_data)

    # Assert
    assert result is not None
    assert result.agent_settings['agent_kind'] == 'acp'
    assert result.agent_settings['acp_server'] == 'codex'
    assert 'agent' not in result.agent_settings


@pytest.mark.asyncio
async def test_update_agent_settings_diff_preserves_unmentioned_defaults(
    async_session_maker,
):
    """
    GIVEN: An organization with existing agent defaults
    WHEN: update_org_app_settings applies a sparse agent_settings_diff within
        the same agent_kind
    THEN: Only the named keys change; the rest of the defaults survive
    """
    # Arrange
    async with async_session_maker() as session:
        org = Org(
            name='test-org',
            agent_settings={
                'agent_kind': 'openhands',
                'agent': 'CodeActAgent',
                'llm': {
                    'model': 'openhands/claude-sonnet-4-5',
                    'base_url': 'https://llm.example.com',
                },
            },
        )
        session.add(org)
        await session.commit()
        org_id = org.id

        update_data = OrgAppSettingsUpdate(
            agent_settings_diff={'llm': {'model': 'openhands/claude-opus-4-5'}}
        )

        # Act
        store = OrgAppSettingsStore(db_session=session)
        result = await store.update_org_app_settings(org_id, update_data)

    # Assert
    assert result is not None
    assert result.agent_settings['llm']['model'] == 'openhands/claude-opus-4-5'
    assert result.agent_settings['llm']['base_url'] == 'https://llm.example.com'
    assert result.agent_settings['agent'] == 'CodeActAgent'


@pytest.mark.asyncio
async def test_update_agent_settings_diff_drops_member_private_keys(
    async_session_maker,
):
    """
    GIVEN: An agent_settings_diff that carries a member-private mcp_config
    WHEN: update_org_app_settings persists it as an org default
    THEN: mcp_config is stripped, so joiners don't inherit one member's
        MCP servers from the org row
    """
    # Arrange
    async with async_session_maker() as session:
        org = Org(name='test-org', agent_settings={'agent_kind': 'openhands'})
        session.add(org)
        await session.commit()
        org_id = org.id

        update_data = OrgAppSettingsUpdate(
            agent_settings_diff={
                'agent': 'CodeActAgent',
                'mcp_config': {'private': {'url': 'https://mcp.example.com'}},
            }
        )

        # Act
        store = OrgAppSettingsStore(db_session=session)
        result = await store.update_org_app_settings(org_id, update_data)

    # Assert
    assert result is not None
    assert result.agent_settings['agent'] == 'CodeActAgent'
    assert not result.agent_settings.get('mcp_config')


@pytest.mark.asyncio
async def test_get_org_by_id_moves_gateway_era_org_to_install_default_when_off(
    async_session_maker,
):
    from unittest.mock import patch

    from server.constants import ORG_SETTINGS_VERSION

    async with async_session_maker() as session:
        org = Org(
            name='gateway-era-org',
            org_version=ORG_SETTINGS_VERSION,
            agent_settings={
                'llm': {
                    'model': 'litellm_proxy/claude-sonnet-4-5',
                    'base_url': 'http://openhands-litellm:4000',
                }
            },
        )
        session.add(org)
        await session.commit()
        org_id = org.id

        with (
            patch('storage.lite_llm_manager.ENABLE_LEGACY_LITELLM', False),
            patch('server.constants.ENABLE_LEGACY_LITELLM', False),
            patch('server.constants.OPENHANDS_LLM_PROVIDER_ROUTE', 'direct'),
            patch('server.constants.OPENHANDS_DEFAULT_LLM_MODEL', 'anthropic/claude-x'),
            patch('server.constants.OPENHANDS_DEFAULT_LLM_BASE_URL', None),
            patch('server.constants.OPENHANDS_DEFAULT_LLM_API_KEY', 'sk-install'),
        ):
            result = await OrgAppSettingsStore(db_session=session).get_org_by_id(org_id)

    assert result is not None
    assert result.agent_settings['llm']['model'] == 'anthropic/claude-x'
    assert result.agent_settings['llm'].get('base_url') is None
    assert result.llm_api_key.get_secret_value() == 'sk-install'


@pytest.mark.asyncio
async def test_org_marketplace_operations_use_displayed_revision(async_session_maker):
    async with async_session_maker() as session:
        a = {'name': 'a', 'source': 'github:o/a'}
        b = {'name': 'b', 'source': 'github:o/b'}
        org = Org(name='operations', registered_marketplaces=[a])
        session.add(org)
        await session.commit()
        store = OrgAppSettingsStore(db_session=session)
        revision = org.updated_at
        update = OrgAppSettingsUpdate.model_validate(
            {
                'last_known_updated_at': revision,
                'settings_edits': [
                    {'path': ['registered_marketplaces'], 'op': 'extend', 'value': [b]},
                    {'path': ['registered_marketplaces'], 'op': 'remove', 'value': [a]},
                ],
            }
        )
        for invalid in (
            update.model_copy(update={'last_known_updated_at': None}),
            update.model_copy(
                update={
                    'registered_marketplaces': None,
                    'settings_edits': update.settings_edits,
                }
            ),
        ):
            with pytest.raises(ValueError, match='require a revision'):
                # Explicit field presence is tracked by the request model.
                await store.update_org_app_settings(org.id, invalid)
        invalid_value = update.model_copy(
            update={
                'settings_edits': [
                    update.settings_edits[0].model_copy(
                        update={'op': 'set', 'value': {}}
                    ),
                ]
            }
        )
        with pytest.raises(ValueError, match='array value'):
            await store.update_org_app_settings(org.id, invalid_value)
        result = await store.update_org_app_settings(org.id, update)
        assert result is not None
        assert [item['name'] for item in result.registered_marketplaces] == ['b']
        assert result.registered_marketplaces[0]['scope'] == 'org'
        with pytest.raises(OrgConcurrentModificationError):
            await store.update_org_app_settings(org.id, update)


@pytest.mark.asyncio
async def test_defaults_write_invalidates_app_revision(async_session_maker):
    from unittest.mock import patch

    from server.routes.org_models import OrgUpdate
    from storage.org_store import OrgStore

    async with async_session_maker() as session:
        org = Org(name='shared-settings-revision')
        session.add(org)
        await session.commit()
        org_id = org.id
        stale = OrgAppSettingsUpdate(
            last_known_updated_at=org.updated_at, max_budget_per_task=10
        )
        with patch('storage.org_store.a_session_maker', async_session_maker):
            await OrgStore.update_org(
                org_id, OrgUpdate(conversation_settings_diff={'max_iterations': 120})
            )
        with pytest.raises(OrgConcurrentModificationError):
            await OrgAppSettingsStore(session).update_org_app_settings(org_id, stale)
        assert org.conversation_settings['max_iterations'] == 120


@pytest.mark.asyncio
async def test_app_settings_authorize_each_write_for_target_org(async_session_maker):
    from sqlalchemy import select

    from storage.org_member import OrgMember
    from storage.role import Role

    async with async_session_maker() as session:
        org = Org(name='settings-target')
        session.add(org)
        await session.flush()
        user = User(id=uuid.uuid4(), current_org_id=org.id)
        session.add(user)
        await session.flush()
        roles = {}
        for name in ('admin', 'member'):
            role = await session.scalar(select(Role).where(Role.name == name))
            if role is None:
                role = Role(name=name, rank=1)
                session.add(role)
                await session.flush()
            roles[name] = role.id
        membership = OrgMember(
            org_id=org.id, user_id=user.id, role_id=roles['admin'], _llm_api_key=''
        )
        session.add(membership)
        await session.commit()
        store = OrgAppSettingsStore(session)
        marketplace = OrgAppSettingsUpdate(registered_marketplaces=[])
        budget = OrgAppSettingsUpdate(max_budget_per_task=10)

        async def update(data):
            return await store.update_org_app_settings(
                org.id, data, user_id=str(user.id)
            )

        assert (await update(marketplace)).registered_marketplaces == []
        membership.role_id = roles['member']
        await session.commit()
        for data in (
            marketplace,
            OrgAppSettingsUpdate(registered_marketplaces=None),
            OrgAppSettingsUpdate(agent_settings_diff={'tool_concurrency_limit': 2}),
            OrgAppSettingsUpdate.model_validate(
                {
                    'settings_edits': [
                        {'path': ['registered_marketplaces'], 'op': 'inherit'},
                    ]
                }
            ),
        ):
            with pytest.raises(PermissionError):
                await update(data)
        assert (await update(budget)).max_budget_per_task == 10
        membership.status = 'inactive'
        await session.commit()
        with pytest.raises(PermissionError):
            await update(budget)
