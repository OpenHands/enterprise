import uuid
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from openhands.sdk.settings import AGENT_SETTINGS_SCHEMA_VERSION
from pydantic import SecretStr

from openhands.app_server.settings.settings_models import Settings
from openhands.app_server.settings.settings_models import Settings as DataSettings

_ACP_ROW = {'schema_version': 9, 'agent_kind': 'acp', 'acp_server': 'claude-code'}


_SUB_AGENT_TOOLS = [
    {'name': name, 'params': {}}
    for name in ('terminal', 'file_editor', 'task_tracker', 'task_tool_set')
]


def _agent_value(settings: Settings, key: str):
    """Navigate into settings.agent_settings using a dot-separated key."""
    obj = settings.agent_settings
    for part in key.split('.'):
        obj = getattr(obj, part)
    return obj


def _secret_value(settings: Settings, key: str):
    """Navigate into settings.agent_settings and unwrap SecretStr values."""
    secret = _agent_value(settings, key)
    return secret.get_secret_value() if secret else None


def _make_settings(
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    max_iterations: int | None = None,
    agent: str | None = None,
    language: str | None = None,
    **extra_agent: object,
) -> DataSettings:
    """Build a DataSettings with diff-only nested settings payloads."""
    top_level: dict = {}
    if language is not None:
        top_level['language'] = language
    s = DataSettings(**top_level)
    llm: dict = {}
    if model is not None:
        llm['model'] = model
    if base_url is not None:
        llm['base_url'] = base_url
    if api_key is not None:
        llm['api_key'] = api_key
    agent_settings_diff: dict = {}
    if agent is not None:
        agent_settings_diff['agent'] = agent
    if llm:
        agent_settings_diff['llm'] = llm
    agent_settings_diff.update(extra_agent)
    payload: dict = {}
    if agent_settings_diff:
        payload['agent_settings_diff'] = agent_settings_diff
    conversation_settings_diff: dict = {}
    if max_iterations is not None:
        conversation_settings_diff['max_iterations'] = max_iterations
    if conversation_settings_diff:
        payload['conversation_settings_diff'] = conversation_settings_diff
    if payload:
        s.update(payload)
    return s


@pytest.mark.asyncio
async def test_title_llm_profile_is_scoped_to_org_membership(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    from sqlalchemy import select

    from storage.org_member import OrgMember

    fixture = org_with_multiple_members_fixture
    admin_user_id = fixture['admin_user_id']
    member_user_id = fixture['member1_user_id']
    org_id = fixture['org_id']
    settings = _make_settings(
        model='openai/gpt-4o',
        base_url='https://api.openai.com/v1',
        api_key='test-key',
    )
    settings.title_llm_profile = 'Titles'

    with patch('storage.saas_settings_store.a_session_maker', async_session_maker):
        await SaasSettingsStore(str(admin_user_id)).store(settings)

    with session_maker() as session:
        members = {
            member.user_id: member.title_llm_profile
            for member in session.execute(
                select(OrgMember).where(OrgMember.org_id == org_id)
            )
            .scalars()
            .all()
        }

    assert members[admin_user_id] == 'Titles'
    assert members[member_user_id] is None

    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        loaded = await SaasSettingsStore(str(admin_user_id)).load()

    assert loaded is not None
    assert loaded.title_llm_profile == 'Titles'


# Mock the database module before importing
with patch('storage.database.a_session_maker'):
    from server.constants import (
        LITE_LLM_API_URL,
    )
    from storage.encrypt_utils import decrypt_legacy_value, encrypt_legacy_value
    from storage.saas_settings_store import SaasSettingsStore
    from storage.user_settings import UserSettings


def test_member_settings_persist_full_effective_agent_settings():
    settings = Settings()
    settings.update(
        {
            'agent_settings_diff': {
                'agent': 'CodeActAgent',
                'llm': {
                    'model': 'anthropic/claude-sonnet-4-5-20250929',
                    'base_url': 'https://api.example.com',
                },
                'condenser': {
                    'enabled': False,
                    'max_size': 128,
                },
            },
            'conversation_settings_diff': {
                'max_iterations': 42,
                'confirmation_mode': True,
                'security_analyzer': 'llm',
            },
        }
    )

    agent = settings.agent_settings
    assert agent.agent == 'CodeActAgent'
    assert agent.llm.model == 'anthropic/claude-sonnet-4-5-20250929'
    assert agent.llm.base_url == 'https://api.example.com'
    assert agent.condenser.enabled is False
    assert agent.condenser.max_size == 128

    # Conversation settings live on the Settings object, not in agent_settings
    assert settings.conversation_settings.max_iterations == 42
    assert settings.conversation_settings.confirmation_mode is True
    assert settings.conversation_settings.security_analyzer == 'llm'


def test_persisted_mcp_config_exposes_only_mcp_secrets():
    settings = Settings(
        agent_settings={
            'llm': {'model': 'test-model', 'api_key': 'llm-key'},
            'mcp_config': {
                'remote': {
                    'url': 'https://mcp.example.com',
                    'headers': {'Authorization': 'Bearer mcp-key'},
                },
                'local': {
                    'command': 'mcp-server',
                    'env': {'API_KEY': 'mcp-env-key'},
                },
            },
        }
    )

    persisted = SaasSettingsStore._get_persisted_agent_settings(settings)
    persisted_mcp = SaasSettingsStore._get_persisted_mcp_config(settings)

    assert 'api_key' not in persisted['llm']
    assert 'mcp_config' not in persisted
    assert persisted_mcp is not None
    assert persisted_mcp['remote']['auth'] == {
        'strategy': 'bearer',
        'value': 'mcp-key',
    }
    assert persisted_mcp['local']['env'] == {'API_KEY': 'mcp-env-key'}


@pytest.fixture
def settings_store(async_session_maker):
    store = SaasSettingsStore('5594c7b6-f959-4b81-92e9-b09c206f5081')
    store.a_session_maker = async_session_maker

    # Patch the load method to read from UserSettings table directly (for testing)
    async def patched_load():
        async with store.a_session_maker() as session:
            from sqlalchemy import select

            result = await session.execute(
                select(UserSettings).filter(
                    UserSettings.keycloak_user_id == store.user_id
                )
            )
            user_settings = result.scalars().first()
            if not user_settings:
                # Return default settings
                return _make_settings(
                    model='anthropic/claude-sonnet-4-5-20250929',
                    api_key='test_api_key',
                    base_url='http://test.url',
                    agent='CodeActAgent',
                    language='en',
                )

            # Decrypt and reconstruct Settings
            agent_dict = user_settings.agent_settings or {}
            # Decrypt llm_api_key into agent_settings.llm.api_key
            if user_settings.llm_api_key:
                decrypted = decrypt_legacy_value(user_settings.llm_api_key)
                agent_dict.setdefault('llm', {})['api_key'] = decrypted

            settings = Settings(
                language=user_settings.language,
                email='test@example.com',
                email_verified=True,
            )
            payload: dict = {}
            if agent_dict:
                payload['agent_settings_diff'] = agent_dict
            if payload:
                settings.update(payload)
            return settings

    # Patch the store method to write to UserSettings table directly (for testing)
    async def patched_store(item):
        if item:
            # Make a copy of the item without email and email_verified
            item_dict = item.model_dump(context={'expose_secrets': True})
            item_dict['llm_api_key'] = _secret_value(item, 'llm.api_key')
            if 'email' in item_dict:
                del item_dict['email']
            if 'email_verified' in item_dict:
                del item_dict['email_verified']
            if 'secrets_store' in item_dict:
                del item_dict['secrets_store']
            if 'llm_profiles' in item_dict:
                del item_dict['llm_profiles']
            # inherited_marketplaces is computed at runtime, not persisted
            if 'inherited_marketplaces' in item_dict:
                del item_dict['inherited_marketplaces']

            # Encrypt the data before storing
            for key in ('llm_api_key', 'search_api_key', 'sandbox_api_key'):
                value = item_dict.get(key)
                if value is not None:
                    item_dict[key] = encrypt_legacy_value(value)
            item_dict['agent_settings'] = item.agent_settings.model_dump(
                mode='json', exclude_none=True
            )

            # Continue with the original implementation
            from sqlalchemy import select

            async with store.a_session_maker() as session:
                result = await session.execute(
                    select(UserSettings).filter(
                        UserSettings.keycloak_user_id == store.user_id
                    )
                )
                existing = result.scalars().first()

                if existing:
                    # Update existing entry
                    for key, value in item_dict.items():
                        if key in existing.__class__.__table__.columns:
                            setattr(existing, key, value)
                    await session.merge(existing)
                else:
                    item_dict['keycloak_user_id'] = store.user_id
                    settings = UserSettings(
                        **{
                            key: value
                            for key, value in item_dict.items()
                            if key in UserSettings.__table__.columns
                        }
                    )
                    session.add(settings)
                await session.commit()

    # Replace the methods with our patched versions
    store.store = patched_store
    store.load = patched_load
    return store


@pytest.mark.asyncio
async def test_store_and_load_keycloak_user(settings_store):
    # Set a UUID-like Keycloak user ID
    settings_store.user_id = '550e8400-e29b-41d4-a716-446655440000'
    settings = DataSettings(
        email='test@example.com',
        email_verified=True,
    )
    settings.update(
        {
            'agent_settings_diff': {
                'agent': 'smith',
                'llm': {
                    'model': 'anthropic/claude-sonnet-4-5-20250929',
                    'api_key': 'secret_key',
                    'base_url': LITE_LLM_API_URL,
                },
                'verification': {
                    'critic_mode': 'all_actions',
                    'critic_enabled': True,
                },
            },
        }
    )

    await settings_store.store(settings)

    # Load and verify settings
    loaded_settings = await settings_store.load()
    assert loaded_settings is not None
    assert _agent_value(loaded_settings, 'verification.critic_mode') == 'all_actions'
    assert _agent_value(loaded_settings, 'verification.critic_enabled') is True
    assert _secret_value(loaded_settings, 'llm.api_key') == 'secret_key'
    assert _agent_value(loaded_settings, 'agent') == 'smith'

    # Verify it was stored in user_settings table with keycloak_user_id
    from sqlalchemy import select

    async with settings_store.a_session_maker() as session:
        result = await session.execute(
            select(UserSettings).filter(
                UserSettings.keycloak_user_id == '550e8400-e29b-41d4-a716-446655440000'
            )
        )
        stored = result.scalars().first()
        assert stored is not None
        assert stored.agent_settings['agent'] == 'smith'


@pytest.mark.asyncio
async def test_load_returns_default_when_not_found(settings_store, async_session_maker):
    file_store = MagicMock()
    file_store.read.side_effect = FileNotFoundError()

    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
    ):
        loaded_settings = await settings_store.load()
        assert loaded_settings is not None
        assert loaded_settings.language == 'en'
        assert _agent_value(loaded_settings, 'agent') == 'CodeActAgent'
        assert _secret_value(loaded_settings, 'llm.api_key') == 'test_api_key'
        assert _agent_value(loaded_settings, 'llm.base_url') == 'http://test.url'


@pytest.mark.asyncio
async def test_encryption(settings_store):
    settings_store.user_id = '5594c7b6-f959-4b81-92e9-b09c206f5081'  # GitHub user ID
    settings = DataSettings(
        email='test@example.com',
        email_verified=True,
    )
    settings.update(
        {
            'agent_settings_diff': {
                'agent': 'smith',
                'llm': {
                    'model': 'anthropic/claude-sonnet-4-5-20250929',
                    'api_key': 'secret_key',
                    'base_url': LITE_LLM_API_URL,
                },
            },
        }
    )
    await settings_store.store(settings)
    from sqlalchemy import select

    async with settings_store.a_session_maker() as session:
        result = await session.execute(
            select(UserSettings).filter(
                UserSettings.keycloak_user_id == '5594c7b6-f959-4b81-92e9-b09c206f5081'
            )
        )
        stored = result.scalars().first()
        # The stored key should be encrypted
        assert stored.llm_api_key != 'secret_key'
        # But we should be able to decrypt it when loading
        loaded_settings = await settings_store.load()
        assert _secret_value(loaded_settings, 'llm.api_key') == 'secret_key'


@pytest.mark.asyncio
async def test_ensure_api_key_keeps_valid_key():
    """When the existing key is valid, it should be kept unchanged."""
    store = SaasSettingsStore('test-user-id-123')
    existing_key = 'sk-existing-key'
    item = _make_settings(model='openhands/gpt-4', api_key=existing_key)

    with patch(
        'storage.saas_settings_store.LiteLlmManager.verify_existing_key',
        new_callable=AsyncMock,
        return_value=True,
    ):
        await store._ensure_api_key(item, 'org-123', openhands_type=True)

        # Key should remain unchanged when it's valid
        assert _secret_value(item, 'llm.api_key') is not None
        assert _secret_value(item, 'llm.api_key') == existing_key


@pytest.mark.asyncio
async def test_ensure_api_key_rotates_invalid_fallback_key():
    from storage.lite_llm_manager import get_openhands_cloud_key_alias

    store = SaasSettingsStore('test-user-id-123')
    item = _make_settings(model='openhands/gpt-4', api_key='')
    expected_alias = get_openhands_cloud_key_alias('test-user-id-123', 'org-123')

    with (
        patch(
            'storage.saas_settings_store.LiteLlmManager.verify_existing_key',
            new_callable=AsyncMock,
            return_value=False,
        ) as mock_verify,
        patch(
            'storage.saas_settings_store.LiteLlmManager.delete_key_by_alias',
            new_callable=AsyncMock,
        ) as mock_delete,
        patch(
            'storage.saas_settings_store.LiteLlmManager.generate_key',
            new_callable=AsyncMock,
            return_value='sk-new-key',
        ) as mock_generate,
    ):
        await store._ensure_api_key(
            item,
            'org-123',
            openhands_type=True,
            fallback_api_key=SecretStr('sk-invalid-key'),
        )

    mock_verify.assert_awaited_once_with(
        'sk-invalid-key',
        'test-user-id-123',
        'org-123',
        openhands_type=True,
    )
    mock_delete.assert_awaited_once_with(key_alias=expected_alias)
    mock_generate.assert_awaited_once_with(
        'test-user-id-123', 'org-123', expected_alias, {'type': 'openhands'}
    )
    assert _secret_value(item, 'llm.api_key') == 'sk-new-key'


@pytest.mark.asyncio
async def test_ensure_api_key_generates_new_key_when_verification_fails():
    """When verification fails, a new managed key is minted under the shared.

    alias after deleting any prior key — symmetric across model types so
    switching to/from an openhands/* model never orphans a key.
    """
    from storage.lite_llm_manager import get_openhands_cloud_key_alias

    store = SaasSettingsStore('test-user-id-123')
    new_key = 'sk-new-key'
    item = _make_settings(model='openhands/gpt-4', api_key='sk-invalid-key')
    expected_alias = get_openhands_cloud_key_alias('test-user-id-123', 'org-123')

    with (
        patch(
            'storage.saas_settings_store.LiteLlmManager.verify_existing_key',
            new_callable=AsyncMock,
            return_value=False,
        ),
        patch(
            'storage.saas_settings_store.LiteLlmManager.delete_key_by_alias',
            new_callable=AsyncMock,
        ) as mock_delete,
        patch(
            'storage.saas_settings_store.LiteLlmManager.generate_key',
            new_callable=AsyncMock,
            return_value=new_key,
        ) as mock_generate,
    ):
        await store._ensure_api_key(item, 'org-123', openhands_type=True)

        assert _secret_value(item, 'llm.api_key') == new_key
        # The openhands branch now deletes the prior key under the shared alias
        # before minting (previously it skipped the delete and orphaned keys).
        mock_delete.assert_awaited_once_with(key_alias=expected_alias)
        mock_generate.assert_awaited_once_with(
            'test-user-id-123', 'org-123', expected_alias, {'type': 'openhands'}
        )


@pytest.mark.asyncio
async def test_ensure_api_key_handles_none_wrapped_fallback_key():
    """A ``SecretStr`` wrapping a Python ``None`` (a member row created with
    ``llm_api_key=None`` -- e.g. a user provisioned while ENABLE_LEGACY_LITELLM was
    off, before the ``OrgMember.llm_api_key`` setter normalized None to '')
    must not crash ``_ensure_api_key``: it must be treated exactly like "no
    key" and a fresh managed key generated, not raise ``TypeError`` from
    pydantic's ``SecretStr.__len__``/``__bool__`` on a bare ``bool()`` check
    (regression: enterprise#474 -- 'Something went wrong storing settings').
    """
    from storage.lite_llm_manager import get_openhands_cloud_key_alias

    store = SaasSettingsStore('test-user-id-123')
    new_key = 'sk-new-key'
    item = _make_settings(model='openhands/gpt-4')
    expected_alias = get_openhands_cloud_key_alias('test-user-id-123', 'org-123')

    with (
        patch(
            'storage.saas_settings_store.LiteLlmManager.delete_key_by_alias',
            new_callable=AsyncMock,
        ) as mock_delete,
        patch(
            'storage.saas_settings_store.LiteLlmManager.generate_key',
            new_callable=AsyncMock,
            return_value=new_key,
        ) as mock_generate,
    ):
        await store._ensure_api_key(
            item,
            'org-123',
            openhands_type=True,
            fallback_api_key=SecretStr(None),  # type: ignore[arg-type]
        )

    assert _secret_value(item, 'llm.api_key') == new_key
    mock_delete.assert_awaited_once_with(key_alias=expected_alias)
    mock_generate.assert_awaited_once_with(
        'test-user-id-123', 'org-123', expected_alias, {'type': 'openhands'}
    )


@pytest.mark.asyncio
async def test_ensure_api_key_skips_when_litellm_disabled():
    """With ENABLE_LEGACY_LITELLM off, _ensure_api_key must not call LiteLlmManager
    at all -- an openhands/* model (virtually every existing user's
    default) would otherwise unconditionally try to mint a key and raise
    ``ValueError`` out of ``LiteLlmManager.generate_key``, surfacing to the
    user as an opaque 500 (enterprise#474; reproduced live against a fleet
    VM running with the flag off).
    """
    store = SaasSettingsStore('test-user-id-123')
    item = _make_settings(model='openhands/gpt-4')

    with (
        patch(
            'storage.saas_settings_store.is_litellm_enabled',
            new_callable=AsyncMock,
            return_value=False,
        ),
        patch(
            'storage.saas_settings_store.LiteLlmManager.verify_existing_key',
            new_callable=AsyncMock,
        ) as mock_verify_existing,
        patch(
            'storage.saas_settings_store.LiteLlmManager.delete_key_by_alias',
            new_callable=AsyncMock,
        ) as mock_delete,
        patch(
            'storage.saas_settings_store.LiteLlmManager.generate_key',
            new_callable=AsyncMock,
        ) as mock_generate,
    ):
        await store._ensure_api_key(item, 'org-123', openhands_type=True)

    mock_verify_existing.assert_not_awaited()
    mock_delete.assert_not_awaited()
    mock_generate.assert_not_awaited()
    # No key was minted, and the (empty) item api_key is left untouched.
    assert _secret_value(item, 'llm.api_key') is None


@pytest.fixture
def org_with_multiple_members_fixture(session_maker):
    """Set up an organization with multiple members for testing LLM settings propagation."""
    from storage.encrypt_utils import decrypt_value
    from storage.org import Org
    from storage.org_member import OrgMember
    from storage.role import Role
    from storage.user import User

    # Fixed UUIDs keep the assertions below readable.
    org_id = uuid.UUID('5594c7b6-f959-4b81-92e9-b09c206f5081')
    admin_user_id = uuid.UUID('5594c7b6-f959-4b81-92e9-b09c206f5082')
    member1_user_id = uuid.UUID('5594c7b6-f959-4b81-92e9-b09c206f5083')
    member2_user_id = uuid.UUID('5594c7b6-f959-4b81-92e9-b09c206f5084')

    with session_maker() as session:
        session.add(Role(id=11, name='admin', rank=1))
        # Create role
        role = Role(id=10, name='member', rank=3)
        session.add(role)

        # Create org
        org = Org(
            id=org_id,
            name='test-org',
            org_version=1,
            enable_proactive_conversation_starters=True,
        )
        session.add(org)

        # Create users
        admin_user = User(
            id=admin_user_id, current_org_id=org_id, user_consents_to_analytics=True
        )
        session.add(admin_user)

        member1_user = User(
            id=member1_user_id, current_org_id=org_id, user_consents_to_analytics=True
        )
        session.add(member1_user)

        member2_user = User(
            id=member2_user_id, current_org_id=org_id, user_consents_to_analytics=True
        )
        session.add(member2_user)

        # Create org members with DIFFERENT initial LLM settings
        admin_member = OrgMember(
            org_id=org_id,
            user_id=admin_user_id,
            role_id=11,
            llm_api_key='admin-initial-key',
            agent_settings_diff={
                'llm': {'model': 'old-model-v1', 'base_url': 'http://old-url-1.com'},
            },
            conversation_settings_diff={'max_iterations': 10},
            status='active',
        )
        session.add(admin_member)

        member1 = OrgMember(
            org_id=org_id,
            user_id=member1_user_id,
            role_id=10,
            llm_api_key='member1-initial-key',
            agent_settings_diff={
                'llm': {'model': 'old-model-v2', 'base_url': 'http://old-url-2.com'},
            },
            conversation_settings_diff={'max_iterations': 20},
            status='active',
        )
        session.add(member1)

        member2 = OrgMember(
            org_id=org_id,
            user_id=member2_user_id,
            role_id=10,
            llm_api_key='member2-initial-key',
            agent_settings_diff={
                'llm': {'model': 'old-model-v3', 'base_url': 'http://old-url-3.com'},
            },
            conversation_settings_diff={'max_iterations': 30},
            status='active',
        )
        session.add(member2)

        session.commit()

    return {
        'org_id': org_id,
        'admin_user_id': admin_user_id,
        'member1_user_id': member1_user_id,
        'member2_user_id': member2_user_id,
        'decrypt_value': decrypt_value,
    }


@pytest.mark.asyncio
async def test_load_canonicalizes_legacy_litellm_proxy_active_llm(
    async_session_maker, org_with_multiple_members_fixture
):
    from sqlalchemy import update

    from storage.org_member import OrgMember
    from storage.user import User

    fixture = org_with_multiple_members_fixture
    admin_user_id = fixture['admin_user_id']
    org_id = fixture['org_id']

    async with async_session_maker() as session:
        await session.execute(
            update(OrgMember)
            .where(OrgMember.org_id == org_id, OrgMember.user_id == admin_user_id)
            .values(
                agent_settings_diff={
                    'llm': {
                        'model': 'litellm_proxy/claude-opus-5',
                        'base_url': LITE_LLM_API_URL,
                    },
                }
            )
        )
        await session.execute(
            update(User)
            .where(User.id == admin_user_id)
            .values(enable_sound_notifications=False)
        )
        await session.commit()

    store = SaasSettingsStore(str(admin_user_id))
    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        loaded = await store.load()

    assert loaded is not None
    assert loaded.agent_settings.llm.model == 'openhands/claude-opus-5'
    assert loaded.agent_settings.llm.base_url is None


@pytest.mark.asyncio
async def test_load_canonicalizes_legacy_litellm_proxy_llm_profiles(
    async_session_maker, org_with_multiple_members_fixture
):
    from sqlalchemy import update

    from storage.org import Org
    from storage.user import User

    fixture = org_with_multiple_members_fixture
    admin_user_id = fixture['admin_user_id']
    org_id = fixture['org_id']

    async with async_session_maker() as session:
        await session.execute(
            update(Org)
            .where(Org.id == org_id)
            .values(
                llm_profiles={
                    'profiles': {
                        'legacy': {
                            'model': 'litellm_proxy/claude-opus-5',
                            'base_url': LITE_LLM_API_URL,
                        },
                        'custom': {
                            'model': 'litellm_proxy/custom-alias',
                            'base_url': LITE_LLM_API_URL,
                        },
                    },
                    'active': 'legacy',
                }
            )
        )
        await session.execute(
            update(User)
            .where(User.id == admin_user_id)
            .values(enable_sound_notifications=False)
        )
        await session.commit()

    store = SaasSettingsStore(str(admin_user_id))
    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        loaded = await store.load()

    assert loaded is not None
    assert loaded.llm_profiles.active == 'legacy'

    legacy = loaded.llm_profiles.require('legacy')
    assert legacy.model == 'openhands/claude-opus-5'
    assert legacy.base_url is None

    custom = loaded.llm_profiles.require('custom')
    assert custom.model == 'litellm_proxy/custom-alias'
    assert custom.base_url == LITE_LLM_API_URL


@pytest.mark.asyncio
async def test_load_represents_bundled_proxy_default_as_openhands(
    async_session_maker, org_with_multiple_members_fixture, monkeypatch
):
    """Self-hosted: a ``litellm_proxy/<route>`` default on the bundled proxy
    loads as the picker's ``openhands/<route>`` with its base_url kept, and the
    seeded ``Default`` profile survives without a DB-backed OpenHands default.
    """
    from sqlalchemy import update

    from server import constants
    from storage import saas_settings_store
    from storage.org_member import OrgMember
    from storage.user import User

    proxy_url = 'http://litellm.test:4000'
    monkeypatch.setattr(constants, 'DEPLOYMENT_MODE', 'self_hosted')
    monkeypatch.setattr(constants, 'LITE_LLM_API_URL', proxy_url)
    monkeypatch.setattr(saas_settings_store, 'LITE_LLM_API_URL', proxy_url)

    fixture = org_with_multiple_members_fixture
    admin_user_id = fixture['admin_user_id']
    org_id = fixture['org_id']

    async with async_session_maker() as session:
        await session.execute(
            update(OrgMember)
            .where(OrgMember.org_id == org_id, OrgMember.user_id == admin_user_id)
            .values(
                agent_settings_diff={
                    'llm': {
                        'model': 'litellm_proxy/claude-sonnet-4-5-20250929',
                        'base_url': proxy_url,
                    },
                }
            )
        )
        await session.execute(
            update(User)
            .where(User.id == admin_user_id)
            .values(enable_sound_notifications=False)
        )
        await session.commit()

    store = SaasSettingsStore(str(admin_user_id))
    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        loaded = await store.load()

    assert loaded is not None
    assert loaded.agent_settings.llm.model == 'openhands/claude-sonnet-4-5-20250929'
    assert loaded.agent_settings.llm.base_url == proxy_url
    assert loaded.llm_profiles.active == 'Default'
    default = loaded.llm_profiles.require('Default')
    assert default.model == 'openhands/claude-sonnet-4-5-20250929'
    assert default.base_url == proxy_url


@pytest.mark.asyncio
async def test_bundled_proxy_load_and_save_preserve_untyped_member_key(
    async_session_maker, org_with_multiple_members_fixture, monkeypatch
):
    from sqlalchemy import update

    from server import constants
    from storage import saas_settings_store
    from storage.lite_llm_manager import (
        LiteLlmManager,
        get_openhands_cloud_key_alias,
    )
    from storage.org_member import OrgMember

    proxy_url = 'http://litellm.test:4000'
    monkeypatch.setattr(constants, 'DEPLOYMENT_MODE', 'self_hosted')
    monkeypatch.setattr(constants, 'LITE_LLM_API_URL', proxy_url)
    monkeypatch.setattr(saas_settings_store, 'LITE_LLM_API_URL', proxy_url)
    fixture = org_with_multiple_members_fixture
    user_id, org_id = fixture['admin_user_id'], fixture['org_id']
    async with async_session_maker() as session:
        await session.execute(
            update(OrgMember)
            .where(OrgMember.org_id == org_id, OrgMember.user_id == user_id)
            .values(
                agent_settings_diff={
                    'llm': {
                        'model': 'litellm_proxy/test-model',
                        'base_url': proxy_url,
                    }
                }
            )
        )
        await session.commit()

    keys = [
        {
            'key_alias': get_openhands_cloud_key_alias(str(user_id), str(org_id)),
            'team_id': str(org_id),
            'key_name': 'admin-initial-key',
            'metadata': {},
        }
    ]
    store = SaasSettingsStore(str(user_id))
    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
        patch.object(
            LiteLlmManager, '_get_all_keys_for_user', AsyncMock(return_value=keys)
        ),
        patch.object(LiteLlmManager, 'delete_key_by_alias', AsyncMock()) as delete_key,
        patch.object(
            LiteLlmManager,
            'generate_key',
            AsyncMock(return_value='unexpected-rotation'),
        ) as generate_key,
    ):
        loaded = await store.load()
        assert loaded is not None
        assert loaded.agent_settings.llm.model == 'openhands/test-model'
        config = saas_settings_store.managed_llm_key_config_from_model(
            loaded.agent_settings.llm.model, loaded.agent_settings.llm.base_url
        )
        assert config is not None and config.openhands_type is False
        await store.store(loaded)
        reloaded = await store.load()

    delete_key.assert_not_awaited()
    generate_key.assert_not_awaited()
    assert reloaded is not None
    assert _secret_value(reloaded, 'llm.api_key') == 'admin-initial-key'


@pytest.mark.asyncio
async def test_load_derives_analytics_consent_from_tos(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    from sqlalchemy import select

    from storage.user import User

    fixture = org_with_multiple_members_fixture
    admin_user_id = fixture['admin_user_id']

    with session_maker() as session:
        user = (
            session.execute(select(User).where(User.id == admin_user_id))
            .scalars()
            .first()
        )
        assert user is not None
        user.user_consents_to_analytics = False
        user.accepted_tos = datetime(2025, 1, 1)
        session.commit()

    store = SaasSettingsStore(str(admin_user_id))
    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        loaded = await store.load()

    assert loaded is not None
    assert loaded.user_consents_to_analytics is True


@pytest.mark.asyncio
async def test_load_without_tos_is_not_consented_even_when_stored_preference_true(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    from sqlalchemy import select

    from storage.user import User

    fixture = org_with_multiple_members_fixture
    admin_user_id = fixture['admin_user_id']

    with session_maker() as session:
        user = (
            session.execute(select(User).where(User.id == admin_user_id))
            .scalars()
            .first()
        )
        assert user is not None
        user.user_consents_to_analytics = True
        user.accepted_tos = None
        session.commit()

    store = SaasSettingsStore(str(admin_user_id))
    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        loaded = await store.load()

    assert loaded is not None
    assert loaded.user_consents_to_analytics is False


@pytest.mark.asyncio
async def test_store_does_not_persist_analytics_consent_override(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    from sqlalchemy import select

    from storage.user import User

    fixture = org_with_multiple_members_fixture
    admin_user_id = fixture['admin_user_id']

    with session_maker() as session:
        user = (
            session.execute(select(User).where(User.id == admin_user_id))
            .scalars()
            .first()
        )
        assert user is not None
        user.user_consents_to_analytics = True
        user.accepted_tos = datetime(2025, 1, 1)
        session.commit()

    settings = _make_settings(
        model='anthropic/claude-sonnet-4',
        base_url='https://api.anthropic.com/v1',
        api_key='external-api-key',
    )
    settings.user_consents_to_analytics = False

    store = SaasSettingsStore(str(admin_user_id))
    with patch('storage.saas_settings_store.a_session_maker', async_session_maker):
        await store.store(settings)

    with session_maker() as session:
        user = (
            session.execute(select(User).where(User.id == admin_user_id))
            .scalars()
            .first()
        )
        assert user is not None
        assert user.user_consents_to_analytics is True


@pytest.mark.asyncio
async def test_store_syncs_external_provider_key_without_broadcasting_settings(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    """A BYOR provider key stays org-wide; the settings around it do not.

    The external key is the org's key for the shared provider, so it still
    fans out to every member row. The agent/conversation settings saved
    alongside it must land on the acting member only.
    """
    from sqlalchemy import select

    from storage.org import Org
    from storage.org_member import OrgMember

    fixture = org_with_multiple_members_fixture
    org_id = fixture['org_id']
    admin_user_id = str(fixture['admin_user_id'])
    decrypt_value = fixture['decrypt_value']

    store = SaasSettingsStore(admin_user_id)
    new_settings = _make_settings(
        model='anthropic/claude-sonnet-4',
        base_url='https://api.anthropic.com/v1',
        max_iterations=100,
        api_key='shared-external-api-key',
    )

    with patch('storage.saas_settings_store.a_session_maker', async_session_maker):
        await store.store(new_settings)

    with session_maker() as session:
        org = session.execute(select(Org).where(Org.id == org_id)).scalars().first()
        assert org is not None
        assert org.agent_settings == {}
        assert org.conversation_settings == {}

        members = {
            str(member.user_id): member
            for member in session.execute(
                select(OrgMember).where(OrgMember.org_id == org_id)
            )
            .scalars()
            .all()
        }
        assert len(members) == 3

        # The shared provider key still reaches every member row.
        for member in members.values():
            assert decrypt_value(member._llm_api_key) == 'shared-external-api-key'

        # Only the acting member's settings changed.
        admin_member = members[admin_user_id]
        assert admin_member.agent_settings_diff['llm']['model'] == (
            'anthropic/claude-sonnet-4'
        )
        assert admin_member.agent_settings_diff['llm']['base_url'] == (
            'https://api.anthropic.com/v1'
        )
        assert admin_member.conversation_settings_diff['max_iterations'] == 100

        member1 = members[str(fixture['member1_user_id'])]
        member2 = members[str(fixture['member2_user_id'])]
        assert member1.agent_settings_diff['llm']['model'] == 'old-model-v2'
        assert member1.conversation_settings_diff['max_iterations'] == 20
        assert member2.agent_settings_diff['llm']['model'] == 'old-model-v3'
        assert member2.conversation_settings_diff['max_iterations'] == 30


@pytest.mark.asyncio
async def test_member_conversation_save_is_sparse_and_follows_parent(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    """Org parent 100; member1 saves unchanged; parent moves to 150.

    The unchanged save must pin nothing, so member1 follows the parent,
    while member2's own divergence (30) survives every parent change.
    """
    from sqlalchemy import select

    from storage.org import Org
    from storage.org_member import OrgMember

    fixture = org_with_multiple_members_fixture
    org_id = fixture['org_id']
    member1_id = str(fixture['member1_user_id'])

    with session_maker() as session:
        org = session.execute(select(Org).where(Org.id == org_id)).scalar_one()
        org.conversation_settings = {'max_iterations': 100}
        member1_row = session.execute(
            select(OrgMember).where(
                OrgMember.org_id == org_id,
                OrgMember.user_id == fixture['member1_user_id'],
            )
        ).scalar_one()
        member1_row.conversation_settings_diff = {}
        member2 = session.execute(
            select(OrgMember).where(
                OrgMember.org_id == org_id,
                OrgMember.user_id == fixture['member2_user_id'],
            )
        ).scalar_one()
        member2.conversation_settings_diff = {'max_iterations': 30}
        session.commit()

    patches = (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
    )
    for p in patches:
        p.start()
    try:
        store = SaasSettingsStore(member1_id)
        loaded = await store.load()
        assert loaded.conversation_settings.max_iterations == 100
        with session_maker() as session:
            org = session.execute(select(Org).where(Org.id == org_id)).scalar_one()
            org.conversation_settings = {'max_iterations': 150}
            session.commit()
        await store.store(loaded)  # unchanged save after the parent changed
        with session_maker() as session:
            member1 = session.execute(
                select(OrgMember).where(
                    OrgMember.org_id == org_id,
                    OrgMember.user_id == fixture['member1_user_id'],
                )
            ).scalar_one()
            assert 'max_iterations' not in (member1.conversation_settings_diff or {})
        assert (await store.load()).conversation_settings.max_iterations == 150
        member2_store = SaasSettingsStore(str(fixture['member2_user_id']))
        assert (await member2_store.load()).conversation_settings.max_iterations == 30
    finally:
        for p in patches:
            p.stop()


@pytest.mark.asyncio
async def test_store_agent_kind_switch_stays_scoped_to_acting_member(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    """GIVEN: An org whose default harness is ``openhands`` and two members.

        with their own agent settings
    WHEN: One member switches their own agent to ACP/Codex via the per-user
        settings save (``POST /api/v1/settings``, no role gate)
    THEN: Only that member's row changes — the org default and every other
        member keep the ``openhands`` harness, so members without Codex
        credentials can still start conversations.
    """
    from sqlalchemy import select

    from storage.org import Org
    from storage.org_member import OrgMember

    # Arrange - give the org an explicit openhands default to overwrite.
    fixture = org_with_multiple_members_fixture
    org_id = fixture['org_id']
    member1_user_id = fixture['member1_user_id']
    member2_user_id = fixture['member2_user_id']
    org_default_agent_settings = {
        'agent_kind': 'openhands',
        'llm': {'model': 'openhands/claude-sonnet-4-5', 'base_url': LITE_LLM_API_URL},
    }
    with session_maker() as session:
        session.get(Org, org_id).agent_settings = org_default_agent_settings
        session.commit()

    acp_settings = _make_settings(
        agent_kind='acp',
        acp_server='codex',
        acp_model='gpt-5.5/high',
    )

    # Act - member 1 saves their own settings.
    with patch('storage.saas_settings_store.a_session_maker', async_session_maker):
        await SaasSettingsStore(str(member1_user_id)).store(acp_settings)

    with session_maker() as session:
        org = session.execute(select(Org).where(Org.id == org_id)).scalars().first()
        members = {
            m.user_id: m
            for m in session.execute(
                select(OrgMember).where(OrgMember.org_id == org_id)
            )
            .scalars()
            .all()
        }

    # Assert - the org default is untouched.
    assert org is not None
    assert org.agent_settings == org_default_agent_settings
    assert org.agent_settings['agent_kind'] == 'openhands'

    # Assert - member 2 never hears about ACP.
    member2_diff = members[member2_user_id].agent_settings_diff
    assert 'agent_kind' not in member2_diff
    assert 'acp_server' not in member2_diff
    assert member2_diff == {
        'llm': {'model': 'old-model-v3', 'base_url': 'http://old-url-3.com'},
    }

    # Assert - the acting member's own save still persisted.
    member1_diff = members[member1_user_id].agent_settings_diff
    assert member1_diff['agent_kind'] == 'acp'
    assert member1_diff['acp_server'] == 'codex'
    assert member1_diff['acp_model'] == 'gpt-5.5/high'


@pytest.mark.asyncio
async def test_store_repropagates_rotated_shared_llm_api_key(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    """A replacement shared provider key must reach every member, not just the.

    first one written.
    """
    from sqlalchemy import select

    from storage.org_member import OrgMember

    fixture = org_with_multiple_members_fixture
    org_id = fixture['org_id']
    decrypt_value = fixture['decrypt_value']
    store = SaasSettingsStore(str(fixture['admin_user_id']))

    def _byor_settings(api_key: str):
        return _make_settings(
            model='anthropic/claude-sonnet-4',
            base_url='https://api.anthropic.com/v1',
            api_key=api_key,
        )

    with patch('storage.saas_settings_store.a_session_maker', async_session_maker):
        await store.store(_byor_settings('shared-key-v1'))
        await store.store(_byor_settings('shared-key-v2'))

    with session_maker() as session:
        members = (
            session.execute(select(OrgMember).where(OrgMember.org_id == org_id))
            .scalars()
            .all()
        )

    assert len(members) == 3
    for member in members:
        assert decrypt_value(member._llm_api_key) == 'shared-key-v2'


@pytest.mark.asyncio
async def test_store_preserves_member_mcp_config_across_scoped_save(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    """The dedicated ``mcp_config`` column survives a member-scoped save.

    ``mcp_config`` is a MEMBER_PRIVATE_AGENT_KEY, so it is stripped from the
    ``agent_settings_diff`` merge and round-trips through its own column
    instead — a later save that doesn't mention it must not drop it.
    """
    from sqlalchemy import select

    from storage.org import Org
    from storage.org_member import OrgMember

    fixture = org_with_multiple_members_fixture
    org_id = fixture['org_id']
    admin_user_id = fixture['admin_user_id']
    store = SaasSettingsStore(str(admin_user_id))

    with_mcp = _make_settings(
        model='anthropic/claude-sonnet-4',
        base_url='https://api.anthropic.com/v1',
        api_key='byor-key',
        mcp_config={'integration-hub': {'url': 'https://mcp.example.com'}},
    )
    without_mcp = _make_settings(
        model='anthropic/claude-opus-4-5',
        base_url='https://api.anthropic.com/v1',
        api_key='byor-key',
    )

    with patch('storage.saas_settings_store.a_session_maker', async_session_maker):
        await store.store(with_mcp)
        await store.store(without_mcp)

    with session_maker() as session:
        org = session.execute(select(Org).where(Org.id == org_id)).scalars().first()
        members = {
            m.user_id: m
            for m in session.execute(
                select(OrgMember).where(OrgMember.org_id == org_id)
            )
            .scalars()
            .all()
        }

    admin_member = members[admin_user_id]
    assert admin_member.mcp_config == {
        'integration-hub': {'url': 'https://mcp.example.com'}
    }
    # Stripped from the diff, and the newer save still landed.
    assert 'mcp_config' not in admin_member.agent_settings_diff
    assert (
        admin_member.agent_settings_diff['llm']['model'] == 'anthropic/claude-opus-4-5'
    )
    # Never leaks to the org defaults or to other members.
    assert org is not None
    assert 'mcp_config' not in org.agent_settings
    assert members[fixture['member1_user_id']].mcp_config is None
    assert members[fixture['member2_user_id']].mcp_config is None


@pytest.mark.asyncio
async def test_store_clears_member_custom_key_when_switching_to_managed_profile(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    from sqlalchemy import select, update

    from storage.org_member import OrgMember

    fixture = org_with_multiple_members_fixture
    admin_user_id = fixture['admin_user_id']
    org_id = fixture['org_id']
    decrypt_value = fixture['decrypt_value']

    async with async_session_maker() as session:
        await session.execute(
            update(OrgMember)
            .where(OrgMember.org_id == org_id, OrgMember.user_id == admin_user_id)
            .values(has_custom_llm_api_key=True)
        )
        await session.commit()

    store = SaasSettingsStore(str(admin_user_id))
    settings = _make_settings(model='openhands/claude-opus-4-5-20251101')
    settings.llm_profiles.save('managed', settings.agent_settings.llm)
    settings.switch_to_profile('managed')

    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch(
            'storage.saas_settings_store.LiteLlmManager.delete_key_by_alias',
            new_callable=AsyncMock,
        ) as mock_delete,
        patch(
            'storage.saas_settings_store.LiteLlmManager.generate_key',
            new_callable=AsyncMock,
            return_value='sk-managed-key',
        ) as mock_generate,
    ):
        await store.store(settings)

    active_profile = settings.llm_profiles.require('managed')
    assert active_profile.api_key is None

    with session_maker() as session:
        member = (
            session.execute(
                select(OrgMember).where(
                    OrgMember.org_id == org_id, OrgMember.user_id == admin_user_id
                )
            )
            .scalars()
            .first()
        )
        assert member is not None
        assert member.has_custom_llm_api_key is False
        assert decrypt_value(member._llm_api_key) == 'sk-managed-key'

    mock_delete.assert_awaited_once()
    mock_generate.assert_awaited_once()


@pytest.mark.asyncio
async def test_clear_stale_org_level_key_when_active_default_is_managed(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    """#421 broken state: org._llm_api_key holds a stale BYOR dummy while the
    active default is a managed openhands model. clear_* must clear it."""
    from storage.org import Org

    fixture = org_with_multiple_members_fixture
    admin_user_id = fixture['admin_user_id']
    org_id = fixture['org_id']

    with session_maker() as session:
        org = session.get(Org, org_id)
        assert org is not None
        org.agent_settings = {'llm': {'model': 'openhands/claude-opus-4-5-20251101'}}
        org.llm_api_key = 'dummymodel'
        # Clear the member's stale BYOR diff so the resolved default is the
        # org-level managed model (load() merges org defaults with the member
        # diff, and the fixture seeds a non-managed member diff).
        admin_member = next(m for m in org.org_members if m.user_id == admin_user_id)
        admin_member.agent_settings_diff = {}
        admin_member.has_custom_llm_api_key = False
        session.commit()

    store = SaasSettingsStore(str(admin_user_id))
    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        cleared = await store.clear_stale_org_level_llm_key_if_managed()

    assert cleared is True
    with session_maker() as session:
        org = session.get(Org, org_id)
        assert org is not None
        assert org._llm_api_key is None


@pytest.mark.asyncio
async def test_clear_stale_org_level_key_skips_when_active_default_is_byor(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    """A legit BYOR-active org keeps its real org-level key — the managed
    classifier is false, so clear_* must not touch it."""
    from storage.org import Org

    fixture = org_with_multiple_members_fixture
    admin_user_id = fixture['admin_user_id']
    org_id = fixture['org_id']

    real_byor_key = 'real-byor-secret'
    with session_maker() as session:
        org = session.get(Org, org_id)
        assert org is not None
        org.agent_settings = {
            'llm': {
                'model': 'anthropic/claude-3-5-sonnet',
                'base_url': 'https://api.anthropic.com/v1',
            }
        }
        org.llm_api_key = real_byor_key
        session.commit()

    store = SaasSettingsStore(str(admin_user_id))
    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        cleared = await store.clear_stale_org_level_llm_key_if_managed()

    assert cleared is False
    with session_maker() as session:
        org = session.get(Org, org_id)
        assert org is not None
        assert org.llm_api_key is not None
        assert org.llm_api_key.get_secret_value() == real_byor_key


@pytest.mark.asyncio
async def test_clear_stale_org_level_key_is_noop_when_already_healed(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    """Idempotency: an already-healed org (active default managed AND
    org._llm_api_key already None) is a no-op — clear_* must return False so the
    caller does not re-rotate the managed key on every load."""
    from storage.org import Org

    fixture = org_with_multiple_members_fixture
    admin_user_id = fixture['admin_user_id']
    org_id = fixture['org_id']

    with session_maker() as session:
        org = session.get(Org, org_id)
        assert org is not None
        org.agent_settings = {'llm': {'model': 'openhands/claude-opus-4-5-20251101'}}
        org.llm_api_key = None
        admin_member = next(m for m in org.org_members if m.user_id == admin_user_id)
        admin_member.agent_settings_diff = {}
        admin_member.has_custom_llm_api_key = False
        session.commit()

    store = SaasSettingsStore(str(admin_user_id))
    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        cleared = await store.clear_stale_org_level_llm_key_if_managed()

    assert cleared is False
    with session_maker() as session:
        org = session.get(Org, org_id)
        assert org is not None
        assert org._llm_api_key is None


@pytest.mark.asyncio
async def test_store_reuses_existing_managed_key_for_blank_openhands_profile(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    from sqlalchemy import select

    from storage.org_member import OrgMember

    fixture = org_with_multiple_members_fixture
    admin_user_id = fixture['admin_user_id']
    org_id = fixture['org_id']
    decrypt_value = fixture['decrypt_value']
    existing_key = 'admin-initial-key'

    store = SaasSettingsStore(str(admin_user_id))
    settings = _make_settings(
        model='openhands/gemini-3-pro-preview',
        api_key='',
    )
    settings.llm_profiles.save('managed', settings.agent_settings.llm)
    settings.switch_to_profile('managed')

    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch(
            'storage.saas_settings_store.LiteLlmManager.verify_existing_key',
            new_callable=AsyncMock,
            return_value=True,
        ) as mock_verify,
        patch(
            'storage.saas_settings_store.LiteLlmManager.delete_key_by_alias',
            new_callable=AsyncMock,
        ) as mock_delete,
        patch(
            'storage.saas_settings_store.LiteLlmManager.generate_key',
            new_callable=AsyncMock,
            return_value='sk-unexpected-rotation',
        ) as mock_generate,
    ):
        await store.store(settings)

    mock_verify.assert_awaited_once_with(
        existing_key,
        str(admin_user_id),
        str(org_id),
        openhands_type=True,
    )
    mock_delete.assert_not_awaited()
    mock_generate.assert_not_awaited()
    assert _secret_value(settings, 'llm.api_key') == existing_key
    assert settings.llm_profiles.require('managed').api_key is None

    with session_maker() as session:
        member = session.scalar(
            select(OrgMember).where(
                OrgMember.org_id == org_id,
                OrgMember.user_id == admin_user_id,
            )
        )
        assert member is not None
        assert member.has_custom_llm_api_key is False
        assert decrypt_value(member._llm_api_key) == existing_key


@pytest.mark.asyncio
async def test_store_rejects_resolved_profile_settings_view(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    """``store()`` refuses a resolved Agent-Profile launch view outright.

    A resolved view (``load(resolve_agent_profile=True)`` / an override) is
    the profile's dump — ref-filtered ``mcp_config``, the referenced LLM
    profile's key — not user-authored settings. Persisting it would corrupt
    the member/org rows, so ``store()`` raises before writing anything.
    """
    from sqlalchemy import select

    from storage.org import Org
    from storage.org_member import OrgMember

    fixture = org_with_multiple_members_fixture
    org_id = fixture['org_id']
    admin_user_id = str(fixture['admin_user_id'])

    store = SaasSettingsStore(admin_user_id)
    resolved_settings = _make_settings(
        model='anthropic/claude-sonnet-4',
        base_url='https://api.anthropic.com/v1',
        api_key='profile-resolved-secret-key',
    )
    # Marks agent_settings as profile-resolved, exactly as load() would when
    # the caller requested resolution and the member has an active profile.
    resolved_settings.active_agent_profile_id = 'profile-1'
    resolved_settings.active_agent_profile_revision = 3
    resolved_settings.enable_sound_notifications = True

    with patch('storage.saas_settings_store.a_session_maker', async_session_maker):
        with pytest.raises(ValueError, match='resolved Agent-Profile'):
            await store.store(resolved_settings)

        # The private marker alone (a resolved load that fell back carries no
        # active_agent_profile_id) must also be refused.
        marked_settings = _make_settings(model='gpt-4o')
        marked_settings._resolved_view = True
        with pytest.raises(ValueError, match='resolved Agent-Profile'):
            await store.store(marked_settings)

    with session_maker() as session:
        org = session.execute(select(Org).where(Org.id == org_id)).scalars().first()
        assert org is not None
        # Nothing was written before the guard fired.
        assert (org.agent_settings or {}).get('llm', {}).get('model') != (
            'anthropic/claude-sonnet-4'
        )

        members = {
            str(member.user_id): member
            for member in session.execute(
                select(OrgMember).where(OrgMember.org_id == org_id)
            )
            .scalars()
            .all()
        }
        member1 = members[str(fixture['member1_user_id'])]
        member2 = members[str(fixture['member2_user_id'])]
        # Other members keep their own pre-existing LLM, untouched.
        assert member1.agent_settings_diff['llm']['model'] == 'old-model-v2'
        assert member2.agent_settings_diff['llm']['model'] == 'old-model-v3'


@pytest.mark.asyncio
async def test_store_keeps_openhands_managed_keys_member_specific(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    """Managed OpenHands keys should not be copied from one member to everyone else."""
    from sqlalchemy import select

    from storage.org import Org
    from storage.org_member import OrgMember

    fixture = org_with_multiple_members_fixture
    org_id = fixture['org_id']
    admin_user_id = str(fixture['admin_user_id'])
    decrypt_value = fixture['decrypt_value']

    store = SaasSettingsStore(admin_user_id)
    new_settings = _make_settings(
        model='openhands/claude-opus-4-5-20251101',
        base_url=LITE_LLM_API_URL,
        max_iterations=75,
        api_key='admin-managed-api-key',
    )

    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch(
            'storage.saas_settings_store.LiteLlmManager.verify_existing_key',
            new_callable=AsyncMock,
            return_value=True,
        ),
    ):
        await store.store(new_settings)

    with session_maker() as session:
        org = session.execute(select(Org).where(Org.id == org_id)).scalars().first()
        assert org is not None
        # A member's own save never rewrites the org-wide defaults.
        assert org.agent_settings == {}
        assert org.conversation_settings == {}

        members = {
            str(member.user_id): member
            for member in session.execute(
                select(OrgMember).where(OrgMember.org_id == org_id)
            )
            .scalars()
            .all()
        }
        assert len(members) == 3

        admin_member = members[admin_user_id]
        assert decrypt_value(admin_member._llm_api_key) == 'admin-managed-api-key'

        member1 = members[str(fixture['member1_user_id'])]
        member2 = members[str(fixture['member2_user_id'])]
        assert decrypt_value(member1._llm_api_key) == 'member1-initial-key'
        assert decrypt_value(member2._llm_api_key) == 'member2-initial-key'

        # Settings keeps the public openhands/ provider prefix in persisted data
        assert admin_member.agent_settings_diff['llm']['model'] == (
            'openhands/claude-opus-4-5-20251101'
        )
        assert admin_member.agent_settings_diff['llm']['base_url'] == LITE_LLM_API_URL
        assert admin_member.conversation_settings_diff['max_iterations'] == 75

        for member in (member1, member2):
            assert member.agent_settings_diff['llm']['model'] != (
                'openhands/claude-opus-4-5-20251101'
            )
            assert member.conversation_settings_diff['max_iterations'] != 75


@pytest.mark.asyncio
async def test_store_keeps_mcp_config_private_to_acting_member(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    """A member's MCP servers must stay scoped to that member's row.

    After Member 1 saves an mcp_config, no other org member sees those
    servers on load, and ``org.agent_settings`` carries no mcp_config so
    new joiners don't inherit them via the org defaults.
    """
    from sqlalchemy import select

    from storage.org import Org
    from storage.org_member import OrgMember

    # Arrange
    fixture = org_with_multiple_members_fixture
    org_id = fixture['org_id']
    admin_user_id = str(fixture['admin_user_id'])
    member1_user_id = str(fixture['member1_user_id'])
    member2_user_id = str(fixture['member2_user_id'])

    user_mcp_config = {
        'mcpServers': {
            'user1': {'url': 'https://user1-mcp-server.com', 'transport': 'sse'}
        },
    }
    # ``mcp_config`` is stored as a flat server map (no ``mcpServers`` wrapper);
    # ``model_dump(mode='json')`` used by ``_get_persisted_agent_settings``
    # produces this flat shape.
    persisted_mcp_config = {
        'user1': {'url': 'https://user1-mcp-server.com', 'transport': 'sse'},
    }
    new_settings = DataSettings()
    new_settings.update(
        {
            'agent_settings_diff': {
                'llm': {
                    'model': 'test-model',
                    'base_url': 'http://non-litellm-url.com',
                    'api_key': 'test-api-key',
                },
                'mcp_config': user_mcp_config,
            },
        }
    )

    # Act — Member 1 (admin) saves the mcp_config
    store = SaasSettingsStore(admin_user_id)
    with patch('storage.saas_settings_store.a_session_maker', async_session_maker):
        await store.store(new_settings)

    # Assert — only the acting member's row carries mcp_config; org and
    # other members do not.
    with session_maker() as session:
        org = session.execute(select(Org).where(Org.id == org_id)).scalars().first()
        members = {
            str(m.user_id): m
            for m in session.execute(
                select(OrgMember).where(OrgMember.org_id == org_id)
            )
            .scalars()
            .all()
        }

    assert 'mcp_config' not in org.agent_settings
    assert members[admin_user_id].mcp_config == persisted_mcp_config
    assert 'mcp_config' not in members[admin_user_id].agent_settings_diff
    assert members[member1_user_id].mcp_config is None
    assert members[member2_user_id].mcp_config is None
    assert 'mcp_config' not in members[member1_user_id].agent_settings_diff
    assert 'mcp_config' not in members[member2_user_id].agent_settings_diff


@pytest.mark.asyncio
async def test_store_skips_ensure_api_key_for_non_openhands_model_without_base_url(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    """When saving a non-OpenHands model with no base URL (basic view BYOR).

    _ensure_api_key should NOT be called, preserving the user's custom API key.

    This is the primary bug fix: users selecting e.g. OpenAI in basic view and
    providing their own API key should not have it overwritten by a proxy key.
    """
    fixture = org_with_multiple_members_fixture
    admin_user_id = str(fixture['admin_user_id'])
    store = SaasSettingsStore(admin_user_id)

    settings = _make_settings(
        model='openai/gpt-5.2',
        api_key='sk-user-custom-openai-key',
    )

    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch.object(store, '_ensure_api_key', new_callable=AsyncMock) as mock_ensure,
    ):
        await store.store(settings)

    mock_ensure.assert_not_called()


@pytest.mark.asyncio
async def test_store_calls_ensure_api_key_for_openhands_model_without_base_url(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    """OpenHands models still require proxy-key verification without a base URL."""
    fixture = org_with_multiple_members_fixture
    admin_user_id = str(fixture['admin_user_id'])
    store = SaasSettingsStore(admin_user_id)

    settings = _make_settings(
        model='openhands/claude-opus-4-5-20251101',
        api_key='sk-stale-openai-key',
    )

    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch.object(store, '_ensure_api_key', new_callable=AsyncMock) as mock_ensure,
    ):
        await store.store(settings)

    mock_ensure.assert_called_once()


@pytest.mark.asyncio
async def test_store_calls_ensure_api_key_when_base_url_is_litellm_proxy(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    """Explicit LiteLLM proxy usage should always verify/generate the API key."""
    fixture = org_with_multiple_members_fixture
    admin_user_id = str(fixture['admin_user_id'])
    store = SaasSettingsStore(admin_user_id)

    settings = _make_settings(
        model='openai/gpt-5.2',
        base_url=LITE_LLM_API_URL,
        api_key='sk-some-key',
    )

    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch.object(store, '_ensure_api_key', new_callable=AsyncMock) as mock_ensure,
    ):
        await store.store(settings)

    mock_ensure.assert_called_once()


@pytest.mark.asyncio
async def test_store_and_load_mcp_config_via_agent_settings(
    async_session_maker, org_with_multiple_members_fixture
):
    """MCP config round-trips through encrypted member storage."""
    fixture = org_with_multiple_members_fixture
    admin_user_id = str(fixture['admin_user_id'])

    admin_mcp_config = {
        'mcpServers': {
            'admin': {
                'url': 'https://admin-private-server.com',
                'transport': 'sse',
                'headers': {'Authorization': 'Bearer admin-secret'},
            }
        },
    }

    admin_store = SaasSettingsStore(admin_user_id)

    admin_settings = DataSettings()
    admin_settings.update(
        {
            'agent_settings_diff': {
                'llm': {
                    'model': 'test-model',
                    'base_url': 'http://non-litellm-url.com',
                    'api_key': 'test-api-key',
                },
                'mcp_config': admin_mcp_config,
            },
        }
    )

    with patch('storage.saas_settings_store.a_session_maker', async_session_maker):
        await admin_store.store(admin_settings)

    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        loaded = await admin_store.load()

    assert loaded is not None
    assert loaded.agent_settings.mcp_config is not None
    assert (
        loaded.agent_settings.mcp_config['admin'].url
        == 'https://admin-private-server.com'
    )
    auth = loaded.agent_settings.mcp_config['admin'].auth
    assert auth is not None
    assert auth.to_http_headers() == {'Authorization': 'Bearer admin-secret'}


@pytest.mark.asyncio
async def test_mcp_config_is_encrypted_at_rest(
    async_session_maker, org_with_multiple_members_fixture
):
    """Keep MCP credentials out of raw database values."""
    import json

    from sqlalchemy import select, text

    from storage.org_member import OrgMember

    admin_user_id = org_with_multiple_members_fixture['admin_user_id']
    settings = DataSettings(
        agent_settings={
            'llm': {
                'model': 'test-model',
                'base_url': 'http://non-litellm-url.com',
                'api_key': 'test-api-key',
            },
            'mcp_config': {
                'private': {
                    'url': 'https://mcp.example.com',
                    'headers': {'Authorization': 'Bearer database-secret'},
                }
            },
        }
    )
    store = SaasSettingsStore(str(admin_user_id))

    with patch('storage.saas_settings_store.a_session_maker', async_session_maker):
        await store.store(settings)

    async with async_session_maker() as session:
        rows = (
            await session.execute(text('SELECT user_id, mcp_config FROM org_member'))
        ).all()
        raw = next(
            value
            for user_id, value in rows
            if str(user_id).replace('-', '') == admin_user_id.hex
        )
        member = (
            await session.execute(
                select(OrgMember).where(OrgMember.user_id == admin_user_id)
            )
        ).scalar_one()

    assert 'database-secret' not in raw
    with pytest.raises(json.JSONDecodeError):
        json.loads(raw)
    assert member.mcp_config is not None
    assert member.mcp_config['private']['auth'] == {
        'strategy': 'bearer',
        'value': 'database-secret',
    }


@pytest.mark.asyncio
async def test_load_migrates_detached_legacy_mcp_config(
    async_session_maker, org_with_multiple_members_fixture
):
    """A current-schema settings row can load a separately stored v4 MCP fragment."""
    from sqlalchemy import select

    from storage.org_member import OrgMember

    admin_user_id = org_with_multiple_members_fixture['admin_user_id']
    async with async_session_maker() as session:
        member = (
            await session.execute(
                select(OrgMember).where(OrgMember.user_id == admin_user_id)
            )
        ).scalar_one()
        member.mcp_config = {
            'mcpServers': {
                'shttp': {
                    'url': 'https://example.com/mcp',
                    'timeout': 60,
                    'auth': 'legacy-token',
                }
            }
        }
        await session.commit()

    store = SaasSettingsStore(str(admin_user_id))
    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        loaded = await store.load()

    assert loaded is not None
    assert loaded.agent_settings.schema_version == AGENT_SETTINGS_SCHEMA_VERSION
    server = loaded.agent_settings.mcp_config['shttp']
    assert server.url == 'https://example.com/mcp'
    assert server.timeout == 60
    assert server.auth is not None
    assert server.auth.to_http_headers() == {'Authorization': 'Bearer legacy-token'}


@pytest.mark.asyncio
async def test_load_degrades_malformed_detached_mcp_config(
    async_session_maker, org_with_multiple_members_fixture
):
    from sqlalchemy import select

    from storage.org_member import OrgMember

    admin_user_id = org_with_multiple_members_fixture['admin_user_id']
    async with async_session_maker() as session:
        member = (
            await session.execute(
                select(OrgMember).where(OrgMember.user_id == admin_user_id)
            )
        ).scalar_one()
        member.mcp_config = {'broken': {'url': ['not', 'a', 'url']}}
        await session.commit()

    store = SaasSettingsStore(str(admin_user_id))
    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        loaded = await store.load()

    assert loaded is not None
    assert loaded.agent_settings.mcp_config == {}


@pytest.mark.asyncio
async def test_load_drops_legacy_org_level_mcp_config(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    """Legacy org-level mcp_config (from before the fix) must not leak.

    to members on load. Members without their own mcp_config see ``None``
    even if the org row still carries a stale value in the database.
    """
    from sqlalchemy import select

    from storage.org import Org
    from storage.user import User

    # Arrange — simulate pre-fix data: org carries an mcp_config that
    # was broadcast at the org level. member1 has no mcp_config of their
    # own.
    fixture = org_with_multiple_members_fixture
    org_id = fixture['org_id']
    member1_user_id = str(fixture['member1_user_id'])

    legacy_org_mcp_config = {
        'mcpServers': {
            'leaked': {'url': 'https://leaked-server.com', 'transport': 'sse'}
        },
    }
    with session_maker() as session:
        org = session.execute(select(Org).where(Org.id == org_id)).scalars().first()
        org.agent_settings = {
            'agent_kind': 'openhands',
            'mcp_config': legacy_org_mcp_config,
        }
        # Populate the nullable bool defaults that the Settings model
        # requires non-None when load() rebuilds the Settings object.
        user = (
            session.execute(select(User).where(User.id == fixture['member1_user_id']))
            .scalars()
            .first()
        )
        user.enable_sound_notifications = False
        session.commit()

    # Act
    store = SaasSettingsStore(member1_user_id)
    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        loaded = await store.load()

    # Assert — legacy org mcp_config is not inherited by member1
    assert loaded is not None
    # The SDK normalizes ``None`` to ``{}`` so the absence of an MCP config
    # surfaces as an empty server map rather than ``None``.
    assert loaded.agent_settings.mcp_config == {}


@pytest.mark.asyncio
async def test_store_and_load_llm_profiles_round_trip(
    async_session_maker, org_with_multiple_members_fixture
):
    """Saved llm_profiles must persist on the User row and round-trip through.

    store → load. Without the user.llm_profiles column they are silently
    dropped on store and always default to empty on load.
    """
    from openhands.sdk.llm import LLM

    fixture = org_with_multiple_members_fixture
    admin_user_id = str(fixture['admin_user_id'])
    admin_store = SaasSettingsStore(admin_user_id)

    settings = DataSettings()
    settings.update(
        {
            'agent_settings_diff': {
                'llm': {
                    'model': 'anthropic/claude-sonnet-4-5-20250929',
                    'base_url': 'https://api.anthropic.com/v1',
                    'api_key': 'active-key',
                },
            },
        }
    )
    settings.llm_profiles.save(
        'work',
        LLM(
            model='anthropic/claude-sonnet-4-5-20250929',
            base_url='https://api.anthropic.com/v1',
            api_key=SecretStr('work-key'),
        ),
    )
    settings.llm_profiles.save(
        'personal',
        LLM(
            model='openai/gpt-5.2',
            base_url='https://api.openai.com/v1',
            api_key=SecretStr('personal-key'),
        ),
    )
    settings.llm_profiles.active = 'work'

    with patch('storage.saas_settings_store.a_session_maker', async_session_maker):
        await admin_store.store(settings)

    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        loaded = await admin_store.load()

    assert loaded is not None
    assert set(loaded.llm_profiles.profiles.keys()) == {'work', 'personal'}
    assert loaded.llm_profiles.active == 'work'

    work = loaded.llm_profiles.require('work')
    assert work.model == 'anthropic/claude-sonnet-4-5-20250929'
    assert work.base_url == 'https://api.anthropic.com/v1'
    assert work.api_key is not None
    assert work.api_key.get_secret_value() == 'work-key'

    personal = loaded.llm_profiles.require('personal')
    assert personal.model == 'openai/gpt-5.2'
    assert personal.api_key.get_secret_value() == 'personal-key'


@pytest.mark.parametrize(
    'llm_profiles_value',
    [
        pytest.param(None, id='pre-migration: llm_profiles is null'),
        pytest.param(
            {'profiles': {}, 'active': None},
            id='already-migrated: profiles dict is empty',
        ),
    ],
)
@pytest.mark.asyncio
async def test_load_with_null_or_empty_llm_profiles_seeds_default_profile(
    async_session_maker, org_with_multiple_members_fixture, llm_profiles_value
):
    """Seed Default profile from legacy config when no profiles exist.

    Rows predating the llm_profiles column read back as None, and already-
    migrated orgs may have an empty profiles dict. Rather than presenting an
    empty profiles UI on upgrade, load() seeds a "Default" profile from the
    legacy agent_settings.llm config (mirroring the OSS FileSettingsStore
    behaviour), with that profile marked active.
    """
    from sqlalchemy import update

    from storage.user import User

    fixture = org_with_multiple_members_fixture
    admin_user_id = fixture['admin_user_id']
    admin_store = SaasSettingsStore(str(admin_user_id))

    seed_settings = _make_settings(
        model='anthropic/claude-sonnet-4-5-20250929',
        api_key='seed-key',
        base_url='https://api.anthropic.com/v1',
    )
    with patch('storage.saas_settings_store.a_session_maker', async_session_maker):
        await admin_store.store(seed_settings)

    async with async_session_maker() as session:
        await session.execute(
            update(User)
            .where(User.id == admin_user_id)
            .values(llm_profiles=llm_profiles_value)
        )
        await session.commit()

    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        loaded = await admin_store.load()

    assert loaded is not None
    assert set(loaded.llm_profiles.profiles.keys()) == {'Default'}
    assert loaded.llm_profiles.active == 'Default'
    default = loaded.llm_profiles.require('Default')
    assert default.model == 'anthropic/claude-sonnet-4-5-20250929'


@pytest.mark.asyncio
async def test_load_persists_seeded_default_profile_onto_org(
    async_session_maker, org_with_multiple_members_fixture
):
    """The seeded Default profile must be written back to org.llm_profiles.

    The seed is otherwise in-memory only, so the org-profiles management API
    (which reads org.llm_profiles directly) would still see an empty list.
    load() backfills it once so the user's last LLM becomes a real stored
    profile on first use of LLM profiles.
    """
    from sqlalchemy import select, update

    from storage.org import Org

    fixture = org_with_multiple_members_fixture
    admin_user_id = fixture['admin_user_id']
    org_id = fixture['org_id']
    admin_store = SaasSettingsStore(str(admin_user_id))

    seed_settings = _make_settings(
        model='anthropic/claude-sonnet-4-5-20250929',
        api_key='seed-key',
        base_url='https://api.anthropic.com/v1',
    )
    with patch('storage.saas_settings_store.a_session_maker', async_session_maker):
        await admin_store.store(seed_settings)

    # Simulate a pre-migration org: no profiles stored yet.
    async with async_session_maker() as session:
        await session.execute(
            update(Org).where(Org.id == org_id).values(llm_profiles=None)
        )
        await session.commit()

    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        await admin_store.load()

    async with async_session_maker() as session:
        org = (
            (await session.execute(select(Org).where(Org.id == org_id)))
            .scalars()
            .first()
        )

    assert org.llm_profiles is not None
    assert set(org.llm_profiles['profiles'].keys()) == {'Default'}
    assert org.llm_profiles['active'] == 'Default'
    persisted_default = org.llm_profiles['profiles']['Default']
    assert persisted_default['model'] == 'anthropic/claude-sonnet-4-5-20250929'
    assert persisted_default['base_url'] == 'https://api.anthropic.com/v1'
    # API key from the legacy config must survive the round-trip so the user
    # doesn't have to re-enter it after the profiles upgrade.
    assert persisted_default['api_key'] == 'seed-key'


@pytest.mark.asyncio
async def test_llm_profiles_are_encrypted_at_rest(
    async_session_maker, org_with_multiple_members_fixture
):
    """The raw value in the user.llm_profiles column must be ciphertext, not.

    a JSON dict — profile api_keys would otherwise leak in DB dumps,
    replicas, and backups. Mirrors the encryption invariant org and
    org_member already enforce on _llm_api_key.
    """
    from openhands.sdk.llm import LLM
    from sqlalchemy import select, text

    from storage.user import User

    fixture = org_with_multiple_members_fixture
    admin_user_id = fixture['admin_user_id']
    admin_store = SaasSettingsStore(str(admin_user_id))

    settings = DataSettings()
    settings.update(
        {
            'agent_settings_diff': {
                'llm': {
                    'model': 'anthropic/claude-sonnet-4-5-20250929',
                    'base_url': 'https://api.anthropic.com/v1',
                    'api_key': 'active-key',
                },
            },
        }
    )
    settings.llm_profiles.save(
        'work',
        LLM(
            model='anthropic/claude-sonnet-4-5-20250929',
            base_url='https://api.anthropic.com/v1',
            api_key=SecretStr('super-secret-byok'),
        ),
    )
    with patch('storage.saas_settings_store.a_session_maker', async_session_maker):
        await admin_store.store(settings)

    async with async_session_maker() as session:
        # Bypass the ORM-level TypeDecorator by reading the raw cell.
        rows = (
            await session.execute(text('SELECT id, llm_profiles FROM "user"'))
        ).all()
    raw = next(
        (r[1] for r in rows if str(r[0]).replace('-', '') == admin_user_id.hex),
        None,
    )
    assert raw is not None
    # The plaintext secret must not appear anywhere in the at-rest payload.
    assert 'super-secret-byok' not in raw
    # And the raw payload must not be parseable as JSON — i.e. it's
    # encrypted, not a serialized profiles dict.
    import json as _json

    with pytest.raises(_json.JSONDecodeError):
        _json.loads(raw)

    # Sanity: ORM read still decrypts correctly.
    async with async_session_maker() as session:
        user = (
            await session.execute(select(User).where(User.id == admin_user_id))
        ).scalar_one()
    assert user.llm_profiles is not None
    assert user.llm_profiles['profiles']['work']['api_key'] == 'super-secret-byok'


@pytest.mark.asyncio
async def test_partial_settings_store_preserves_existing_mcp_config(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    from sqlalchemy import select

    from storage.org_member import OrgMember

    admin_user_id = str(org_with_multiple_members_fixture['admin_user_id'])
    org_id = org_with_multiple_members_fixture['org_id']
    store = SaasSettingsStore(admin_user_id)

    initial_settings = _make_settings(
        model='test-model',
        base_url='http://test-url.com',
        api_key='test-key',
        mcp_config={
            'integration-hub': {
                'url': 'https://mcp.example.com',
                'headers': {'Authorization': 'Bearer secret'},
            }
        },
    )
    partial_settings = _make_settings(
        model='updated-model',
        base_url='http://test-url.com',
        api_key='updated-key',
    )

    with patch('storage.saas_settings_store.a_session_maker', async_session_maker):
        await store.store(initial_settings)
        await store.store(partial_settings)

    with session_maker() as session:
        member = session.execute(
            select(OrgMember)
            .where(OrgMember.org_id == org_id)
            .where(
                OrgMember.user_id == org_with_multiple_members_fixture['admin_user_id']
            )
        ).scalar_one()

    assert member.mcp_config == {
        'integration-hub': {
            'url': 'https://mcp.example.com',
            'auth': {'strategy': 'bearer', 'value': 'secret'},
        }
    }


@pytest.mark.asyncio
async def test_partial_store_migrates_legacy_member_mcp_config(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    from sqlalchemy import select

    from storage.org_member import OrgMember

    fixture = org_with_multiple_members_fixture
    org_id = fixture['org_id']
    admin_user_id = fixture['admin_user_id']
    legacy_config = {
        'integration-hub': {
            'url': 'https://mcp.example.com',
            'auth': {'strategy': 'bearer', 'value': 'legacy-secret'},
        }
    }
    async with async_session_maker() as session:
        member = (
            await session.execute(
                select(OrgMember)
                .where(OrgMember.org_id == org_id)
                .where(OrgMember.user_id == admin_user_id)
            )
        ).scalar_one()
        member.mcp_config = None
        member.agent_settings_diff = {
            **member.agent_settings_diff,
            'mcp_config': legacy_config,
        }
        await session.commit()

    settings = _make_settings(
        model='updated-model',
        base_url='http://test-url.com',
        api_key='updated-key',
    )
    store = SaasSettingsStore(str(admin_user_id))
    with patch('storage.saas_settings_store.a_session_maker', async_session_maker):
        await store.store(settings)

    with session_maker() as session:
        member = session.execute(
            select(OrgMember)
            .where(OrgMember.org_id == org_id)
            .where(OrgMember.user_id == admin_user_id)
        ).scalar_one()

    assert member.mcp_config == legacy_config
    assert 'mcp_config' not in member.agent_settings_diff


@pytest.mark.asyncio
async def test_load_resolves_active_default_profile_from_verified_model_default(
    async_session_maker, org_with_multiple_members_fixture
):
    from sqlalchemy import select, update

    from server.verified_models.verified_model_service import StoredVerifiedModel
    from storage.org import Org
    from storage.org_member import OrgMember

    fixture = org_with_multiple_members_fixture
    admin_user_id = fixture['admin_user_id']
    org_id = fixture['org_id']

    async with async_session_maker() as session:
        await session.execute(
            update(Org)
            .where(Org.id == org_id)
            .values(
                llm_profiles={
                    'profiles': {
                        'Default': {'model': 'openhands/stale-default'},
                        'Pinned': {'model': 'anthropic/claude-sonnet-4-5'},
                    },
                    'active': 'Default',
                }
            )
        )
        await session.execute(
            update(OrgMember)
            .where(OrgMember.org_id == org_id, OrgMember.user_id == admin_user_id)
            .values(agent_settings_diff={'llm': {'model': 'openhands/stale-default'}})
        )
        session.add(
            StoredVerifiedModel(
                model_name='gpt-5.2',
                provider='openhands',
                is_enabled=True,
                is_verified=True,
                is_free=True,
                is_default=True,
            )
        )
        await session.commit()

    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        loaded = await SaasSettingsStore(str(admin_user_id)).load()

    assert loaded is not None
    assert loaded.llm_profiles.require('Default').model == 'openhands/gpt-5.2'
    assert loaded.llm_profiles.require('Pinned').model == 'anthropic/claude-sonnet-4-5'
    assert loaded.agent_settings.llm.model == 'openhands/gpt-5.2'

    async with async_session_maker() as session:
        default_row = (
            await session.execute(
                select(StoredVerifiedModel).where(
                    StoredVerifiedModel.model_name == 'gpt-5.2'
                )
            )
        ).scalar_one()
        default_row.is_default = False
        session.add(
            StoredVerifiedModel(
                model_name='minimax-m2.5',
                provider='openhands',
                is_enabled=True,
                is_verified=True,
                is_free=True,
                is_default=True,
            )
        )
        await session.commit()

    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        loaded = await SaasSettingsStore(str(admin_user_id)).load()

    assert loaded is not None
    assert loaded.llm_profiles.require('Default').model == 'openhands/minimax-m2.5'
    assert loaded.llm_profiles.require('Pinned').model == 'anthropic/claude-sonnet-4-5'
    assert loaded.agent_settings.llm.model == 'openhands/minimax-m2.5'

    async with async_session_maker() as session:
        org = (await session.execute(select(Org).where(Org.id == org_id))).scalar_one()
    assert org.llm_profiles['profiles']['Default']['model'] == 'openhands/stale-default'


@pytest.mark.parametrize('route', ['proxy', 'direct'])
@pytest.mark.parametrize('stored_default', [None, 'openhands/stale-default'])
async def test_self_hosted_default_ignores_cloud_catalogue(
    async_session_maker,
    org_with_multiple_members_fixture,
    monkeypatch,
    route,
    stored_default,
):
    from sqlalchemy import select

    from server import constants
    from server.routes import org_profiles
    from server.verified_models.verified_model_service import StoredVerifiedModel
    from storage.org import Org
    from storage.org_member import OrgMember

    monkeypatch.setattr(constants, 'DEPLOYMENT_MODE', 'self_hosted')
    monkeypatch.setattr(constants, 'OPENHANDS_LLM_PROVIDER_ROUTE', route)
    monkeypatch.setattr(constants, 'LITE_LLM_API_URL', 'http://litellm.test:4000')
    monkeypatch.setattr(constants, 'LITELLM_DEFAULT_MODEL', 'litellm_proxy/local-model')
    monkeypatch.setattr(constants, 'OPENHANDS_DEFAULT_LLM_MODEL', 'openai/direct-model')
    monkeypatch.setattr(
        constants, 'OPENHANDS_DEFAULT_LLM_BASE_URL', 'https://llm.example.com/v1'
    )
    monkeypatch.setattr(constants, 'OPENHANDS_DEFAULT_LLM_API_KEY', 'test-direct-key')
    fixture = org_with_multiple_members_fixture
    org_id, user_id = fixture['org_id'], fixture['admin_user_id']
    async with async_session_maker() as session:
        org = await session.get(Org, org_id)
        org.llm_profiles = (
            {'profiles': {'Default': {'model': stored_default}}, 'active': 'Default'}
            if stored_default
            else None
        )
        original_profiles = org.llm_profiles
        org.agent_settings = {
            'llm': {'model': 'openhands/stale-default', 'base_url': None}
        }
        org.llm_api_key = None
        member = (
            await session.execute(
                select(OrgMember).where(
                    OrgMember.org_id == org_id, OrgMember.user_id == user_id
                )
            )
        ).scalar_one()
        member.agent_settings_diff = {
            'llm': {'model': 'openhands/stale-default', 'base_url': None}
        }
        member.llm_api_key = None
        session.add(
            StoredVerifiedModel(
                model_name='cloud-only-model',
                provider='openhands',
                is_enabled=True,
                is_verified=True,
                is_default=True,
            )
        )
        await session.commit()

    expected_model = (
        'openai/direct-model' if route == 'direct' else 'openhands/local-model'
    )
    expected_url = (
        'https://llm.example.com/v1'
        if route == 'direct'
        else 'http://litellm.test:4000'
    )
    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
        patch('server.routes.org_profiles.a_session_maker', async_session_maker),
        patch('storage.org_member_store.a_session_maker', async_session_maker),
    ):
        for _ in range(2):
            loaded = await SaasSettingsStore(str(user_id)).load()
            assert loaded.agent_settings.llm.model == expected_model
            assert loaded.agent_settings.llm.base_url == expected_url
            assert loaded.llm_profiles.require('Default').model == expected_model
            if route == 'direct':
                assert (
                    loaded.agent_settings.llm.api_key.get_secret_value()
                    == 'test-direct-key'
                )
        detail = await org_profiles.get_profile(org_id, 'Default', str(user_id))
        assert detail.llm['model'] == expected_model
        assert detail.llm['base_url'] == expected_url
        assert 'test-direct-key' not in str(detail.model_dump())

    if original_profiles is not None:
        async with async_session_maker() as session:
            org = await session.get(Org, org_id)
            assert org.llm_profiles == original_profiles


@pytest.mark.asyncio
async def test_partial_store_preserves_malformed_legacy_member_mcp_config(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    from sqlalchemy import select

    from storage.org_member import OrgMember

    fixture = org_with_multiple_members_fixture
    org_id = fixture['org_id']
    admin_user_id = fixture['admin_user_id']
    malformed_config = {'broken': {'url': ['not', 'a', 'url']}}
    async with async_session_maker() as session:
        member = (
            await session.execute(
                select(OrgMember)
                .where(OrgMember.org_id == org_id)
                .where(OrgMember.user_id == admin_user_id)
            )
        ).scalar_one()
        member.mcp_config = None
        member.agent_settings_diff = {
            **member.agent_settings_diff,
            'mcp_config': malformed_config,
        }
        await session.commit()

    settings = _make_settings(
        model='updated-model',
        base_url='http://test-url.com',
        api_key='updated-key',
    )
    store = SaasSettingsStore(str(admin_user_id))
    with patch('storage.saas_settings_store.a_session_maker', async_session_maker):
        await store.store(settings)

    with session_maker() as session:
        member = session.execute(
            select(OrgMember)
            .where(OrgMember.org_id == org_id)
            .where(OrgMember.user_id == admin_user_id)
        ).scalar_one()

    assert member.mcp_config == malformed_config
    assert 'mcp_config' not in member.agent_settings_diff


@pytest.mark.asyncio
async def test_store_replaces_mcp_config_on_delete(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    """Deleting a server from a member's mcp_config sticks on the acting.

    member's row and never touches other members' rows.

    Combines the APP-1862 wholesale-replacement contract (deletes are not
    resurrected by deep_merge) with the per-member privacy contract.
    """
    from sqlalchemy import select

    from storage.org_member import OrgMember

    # Arrange — Member 1 (admin) starts with 3 MCP servers
    fixture = org_with_multiple_members_fixture
    org_id = fixture['org_id']
    admin_user_id = str(fixture['admin_user_id'])
    member1_user_id = str(fixture['member1_user_id'])

    store = SaasSettingsStore(admin_user_id)
    initial_mcp_config = {
        'mcpServers': {
            'server1': {'url': 'https://server1.com', 'transport': 'sse'},
            'server2': {'url': 'https://server2.com', 'transport': 'sse'},
            'server3': {'url': 'https://server3.com', 'transport': 'sse'},
        },
    }
    initial_settings = DataSettings()
    initial_settings.update(
        {
            'agent_settings_diff': {
                'llm': {
                    'model': 'test-model',
                    'base_url': 'http://test-url.com',
                    'api_key': 'test-key',
                },
                'mcp_config': initial_mcp_config,
            },
        }
    )
    with patch('storage.saas_settings_store.a_session_maker', async_session_maker):
        await store.store(initial_settings)

    # Act — re-save with server3 removed
    updated_mcp_config = {
        'mcpServers': {
            'server1': {'url': 'https://server1.com', 'transport': 'sse'},
            'server2': {'url': 'https://server2.com', 'transport': 'sse'},
        },
    }
    updated_settings = DataSettings()
    updated_settings.update(
        {
            'agent_settings_diff': {
                'llm': {
                    'model': 'test-model',
                    'base_url': 'http://test-url.com',
                    'api_key': 'test-key',
                },
                'mcp_config': updated_mcp_config,
            },
        }
    )
    with patch('storage.saas_settings_store.a_session_maker', async_session_maker):
        await store.store(updated_settings)

    # Assert — server3 is gone from the acting member; other members were
    # never touched by either save.
    with session_maker() as session:
        members = {
            str(m.user_id): m
            for m in session.execute(
                select(OrgMember).where(OrgMember.org_id == org_id)
            )
            .scalars()
            .all()
        }

    # ``mcp_config`` is stored as a flat server map (no ``mcpServers``
    # wrapper); reach directly into it.
    admin_servers = members[admin_user_id].mcp_config or {}
    assert set(admin_servers.keys()) == {'server1', 'server2'}
    assert 'mcp_config' not in members[admin_user_id].agent_settings_diff
    assert members[member1_user_id].mcp_config is None
    assert 'mcp_config' not in members[member1_user_id].agent_settings_diff


class TestGetEffectiveLlmApiKey:
    """Regression tests for SaasSettingsStore._get_effective_llm_api_key() - GitHub #14898."""

    def test_returns_member_key_when_has_custom_is_true(self):
        """When has_custom_llm_api_key is True, returns member's LLM API key."""
        from pydantic import SecretStr

        from storage.saas_settings_store import SaasSettingsStore

        org = MagicMock()
        org.llm_api_key = SecretStr('org-api-key')

        member = MagicMock()
        member.has_custom_llm_api_key = True
        member.llm_api_key = SecretStr('member-api-key')

        result = SaasSettingsStore._get_effective_llm_api_key(org, member)

        assert result == SecretStr('member-api-key')

    def test_returns_org_key_and_does_not_access_member_key_when_has_custom_is_false(
        self,
    ):
        """When has_custom_llm_api_key is False, returns org key without accessing member key.

        This is a regression test for GitHub #14898. Previously, the code would fall back
        to org_member.llm_api_key even when has_custom_llm_api_key was False, which
        caused decryption errors when the member had no custom key set (empty/null stored value).
        """
        from pydantic import SecretStr

        from storage.saas_settings_store import SaasSettingsStore

        org = MagicMock()
        org.llm_api_key = SecretStr('org-api-key')

        member = MagicMock()
        member.has_custom_llm_api_key = False

        # Set llm_api_key to raise an error if accessed - this verifies we don't access it
        def raise_on_access():
            raise AssertionError(
                'member.llm_api_key should not be accessed when has_custom_llm_api_key is False'
            )

        type(member).llm_api_key = PropertyMock(side_effect=raise_on_access)

        result = SaasSettingsStore._get_effective_llm_api_key(org, member)

        # Must return org key when has_custom_llm_api_key is False
        assert result == SecretStr('org-api-key')

    def test_falls_back_to_managed_member_key_when_org_key_unset(self):
        """has_custom False + no org key: fall back to the managed key on the member row.

        Managed/proxy keys are persisted on org_member.llm_api_key with
        has_custom_llm_api_key=False. #14898 dropped this fallback entirely, which
        left managed-key users with no key (and wiped it on settings save).
        """
        from pydantic import SecretStr

        from storage.saas_settings_store import SaasSettingsStore

        org = MagicMock()
        org.llm_api_key = None

        member = MagicMock()
        member.has_custom_llm_api_key = False
        member._llm_api_key = 'encrypted-managed-key'  # truthy => set
        type(member).llm_api_key = PropertyMock(return_value=SecretStr('managed-key'))

        result = SaasSettingsStore._get_effective_llm_api_key(org, member)

        assert result == SecretStr('managed-key')

    def test_returns_none_without_decrypting_when_member_key_unset(self):
        """has_custom False, no org key, empty member key: None, never decrypt (#14898)."""
        from storage.saas_settings_store import SaasSettingsStore

        org = MagicMock()
        org.llm_api_key = None

        member = MagicMock()
        member.has_custom_llm_api_key = False
        member._llm_api_key = ''  # falsy => not set; must NOT decrypt
        type(member).llm_api_key = PropertyMock(
            side_effect=AssertionError('should not decrypt an unset member key')
        )

        result = SaasSettingsStore._get_effective_llm_api_key(org, member)

        assert result is None


@pytest.mark.asyncio
async def test_acp_switch_does_not_overwrite_org_llm_profiles(
    async_session_maker, org_with_multiple_members_fixture
):
    """A member switching to an ACP harness must not touch org.llm_profiles.

    On installs where the org's LLM connection lives in a profile rather than
    in agent_settings, that profile is the only record of the org's model and
    base_url. Switching to ACP leaves agent_settings.llm at SDK defaults, so
    letting a member's save reach the org row would overwrite the connection
    with a placeholder.
    """
    from openhands.sdk.llm import LLM
    from sqlalchemy import select

    from storage.org import Org

    fixture = org_with_multiple_members_fixture
    org_id = fixture['org_id']
    member_store = SaasSettingsStore(str(fixture['member1_user_id']))

    good = LLM(
        model='litellm_proxy/claude-sonnet-4-5-20250929',
        base_url='http://openhands-litellm.openhands.svc.cluster.local:4000',
        api_key=SecretStr('org-key'),
    )
    async with async_session_maker() as session:
        org = (await session.execute(select(Org).where(Org.id == org_id))).scalar_one()
        org.llm_profiles = {
            'profiles': {'Default': good.model_dump(mode='json')},
            'active': 'Default',
        }
        await session.commit()

    settings = DataSettings()
    settings.update({'agent_settings_diff': {'agent_kind': 'acp'}})
    with patch('storage.saas_settings_store.a_session_maker', async_session_maker):
        await member_store.store(settings)

    async with async_session_maker() as session:
        org = (await session.execute(select(Org).where(Org.id == org_id))).scalar_one()
    profile = (org.llm_profiles or {})['profiles']['Default']
    assert profile['model'] == 'litellm_proxy/claude-sonnet-4-5-20250929'
    assert (
        profile['base_url']
        == 'http://openhands-litellm.openhands.svc.cluster.local:4000'
    )


def test_profile_sync_skips_non_openhands_agent_kind():
    """sync_active_profile_from_settings must leave the active profile alone.

    for a non-OpenHands agent, whose llm block is an unused placeholder.
    """
    from openhands.sdk.llm import LLM

    settings = DataSettings()
    settings.llm_profiles.save(
        'Default',
        LLM(model='litellm_proxy/claude-sonnet-4-5-20250929', base_url='http://x:4000'),
    )
    settings.llm_profiles.active = 'Default'

    settings.update({'agent_settings_diff': {'agent_kind': 'acp'}})
    settings.sync_active_profile_from_settings()

    active = settings.llm_profiles.require('Default')
    assert active.model == 'litellm_proxy/claude-sonnet-4-5-20250929'
    assert active.base_url == 'http://x:4000'


async def _seed_litellm_off_member(
    async_session_maker, fixture, *, org_llm: dict, member_key: str | None
) -> None:
    """One member in the shape signup leaves: model on the org, key on the member."""
    from sqlalchemy import select, text

    from storage.org import Org
    from storage.org_member import OrgMember

    async with async_session_maker() as session:
        org = await session.get(Org, fixture['org_id'])
        org.agent_settings = {'llm': org_llm}
        org.llm_profiles = None
        member = (
            await session.execute(
                select(OrgMember).where(
                    OrgMember.org_id == fixture['org_id'],
                    OrgMember.user_id == fixture['admin_user_id'],
                )
            )
        ).scalar_one()
        member.agent_settings_diff = {}
        member.llm_api_key = member_key
        # Every real install has this row from migration 160; the test template truncates it.
        await session.execute(
            text(
                'INSERT INTO verified_models '
                '(model_name, provider, is_enabled, is_verified, is_free, is_default) '
                "VALUES ('deepseek-v4-flash', 'openhands', true, true, true, true)"
            )
        )
        await session.commit()


async def _launch_settings(
    async_session_maker,
    user_id,
    *,
    litellm: bool,
    install_default: bool = True,
    override_agent_profile_id: str | None = None,
):
    store = SaasSettingsStore(str(user_id))
    direct = not litellm and install_default
    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
        patch('storage.feature_flag_store.a_session_maker', async_session_maker),
        patch('storage.lite_llm_manager.ENABLE_LEGACY_LITELLM', litellm),
        patch('server.constants.ENABLE_LEGACY_LITELLM', litellm),
        patch(
            'server.constants.OPENHANDS_LLM_PROVIDER_ROUTE',
            'direct' if direct else None,
        ),
        patch(
            'server.constants.OPENHANDS_DEFAULT_LLM_MODEL',
            'anthropic/claude-x' if direct else None,
        ),
        patch('server.constants.OPENHANDS_DEFAULT_LLM_BASE_URL', None),
        patch(
            'server.constants.OPENHANDS_DEFAULT_LLM_API_KEY',
            'sk-install' if direct else None,
        ),
    ):
        return await store.load(
            resolve_agent_profile=True,
            override_agent_profile_id=override_agent_profile_id,
        )


@pytest.mark.asyncio
async def test_litellm_off_fresh_member_launches_install_default(
    async_session_maker, org_with_multiple_members_fixture
):
    """The seeded OpenHands default must not override the direct install default."""
    fixture = org_with_multiple_members_fixture
    await _seed_litellm_off_member(
        async_session_maker,
        fixture,
        org_llm={'model': 'anthropic/claude-x', 'base_url': None},
        member_key='sk-install',
    )

    loaded = await _launch_settings(
        async_session_maker, fixture['admin_user_id'], litellm=False
    )

    assert loaded is not None
    assert loaded.agent_settings.llm.model == 'anthropic/claude-x'
    assert loaded.agent_settings.llm.base_url is None
    assert loaded.agent_settings.llm.api_key.get_secret_value() == 'sk-install'


@pytest.mark.asyncio
async def test_litellm_off_member_from_gateway_era_launches_install_default(
    async_session_maker, org_with_multiple_members_fixture
):
    """A member created while LiteLLM was on moves to the install default and key."""
    fixture = org_with_multiple_members_fixture
    await _seed_litellm_off_member(
        async_session_maker,
        fixture,
        org_llm={
            'model': 'litellm_proxy/claude-sonnet-4-5',
            'base_url': 'http://oh-main-litellm.openhands.svc.cluster.local:4000',
        },
        member_key='sk-litellm-virtual-key',
    )

    loaded = await _launch_settings(
        async_session_maker, fixture['admin_user_id'], litellm=False
    )

    assert loaded is not None
    assert loaded.agent_settings.llm.model == 'anthropic/claude-x'
    assert loaded.agent_settings.llm.base_url is None
    assert loaded.agent_settings.llm.api_key.get_secret_value() == 'sk-install'


@pytest.mark.asyncio
async def test_litellm_on_member_still_launches_openhands_default(
    async_session_maker, org_with_multiple_members_fixture
):
    fixture = org_with_multiple_members_fixture
    await _seed_litellm_off_member(
        async_session_maker,
        fixture,
        org_llm={'model': 'litellm_proxy/claude-sonnet-4-5', 'base_url': None},
        member_key='sk-litellm-virtual-key',
    )

    loaded = await _launch_settings(
        async_session_maker, fixture['admin_user_id'], litellm=True
    )

    assert loaded is not None
    assert loaded.agent_settings.llm.model == 'openhands/deepseek-v4-flash'
    assert loaded.agent_settings.llm.api_key.get_secret_value() == (
        'sk-litellm-virtual-key'
    )


def test_managed_llm_key_config_treats_linked_llm_as_byok():
    """An LLM linked to a provider connection is never classified as managed,
    even when its base_url is the managed proxy (the connection supplies a
    user-owned key)."""
    from server.constants import LITE_LLM_API_URL
    from storage.saas_settings_store import managed_llm_key_config_from_model

    assert (
        managed_llm_key_config_from_model('openhands/claude', LITE_LLM_API_URL)
        is not None
    )
    assert (
        managed_llm_key_config_from_model(
            'openhands/claude', LITE_LLM_API_URL, provider_connection_id='c1'
        )
        is None
    )


def test_managed_llm_key_config_treats_openhands_cloud_as_byok_without_gateway():
    """With the LiteLLM gateway off, an ``openhands/`` model on the public
    OpenHands proxy is OpenHands Cloud with a user-owned key, so it is not a
    managed key. Without an explicit base_url it still counts as managed, so
    the gateway-off repair of leftover defaults is unchanged."""
    from storage.saas_settings_store import managed_llm_key_config_from_model

    with patch('server.constants.ENABLE_LEGACY_LITELLM', False):
        assert (
            managed_llm_key_config_from_model(
                'openhands/claude', 'https://llm-proxy.app.all-hands.dev'
            )
            is None
        )
        assert managed_llm_key_config_from_model('openhands/claude', None) is not None


@pytest.mark.asyncio
async def test_member_diff_without_tools_keeps_the_org_tool_selection(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    from storage.org import Org

    fixture = org_with_multiple_members_fixture
    with session_maker() as session:
        org = session.get(Org, fixture['org_id'])
        assert org is not None
        org.agent_settings = {
            'schema_version': 9,
            'tools': [{'name': 'terminal', 'params': {}}],
        }
        admin = next(
            m for m in org.org_members if m.user_id == fixture['admin_user_id']
        )
        admin.agent_settings_diff = {
            'schema_version': 1,
            'llm': {'model': 'openhands/claude-opus-4-5-20251101'},
        }
        session.commit()
    store = SaasSettingsStore(str(fixture['admin_user_id']))

    with _patched_sessions(async_session_maker):
        loaded = await store.load()

    assert loaded is not None
    assert [tool.name for tool in loaded.agent_settings.tools or []] == ['terminal']


async def _seed_admin_diff(session_maker, fixture, diff):
    from storage.org import Org

    with session_maker() as session:
        org = session.get(Org, fixture['org_id'])
        assert org is not None
        admin = next(
            m for m in org.org_members if m.user_id == fixture['admin_user_id']
        )
        admin.agent_settings_diff = {**admin.agent_settings_diff, **diff}
        session.commit()


def _patched_sessions(async_session_maker):
    from contextlib import ExitStack

    stack = ExitStack()
    for target in (
        'storage.saas_settings_store.a_session_maker',
        'storage.user_store.a_session_maker',
        'storage.org_store.a_session_maker',
    ):
        stack.enter_context(patch(target, async_session_maker))
    return stack


@pytest.mark.asyncio
async def test_retired_tool_switches_do_not_outlive_a_save(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    from storage.org_member import OrgMember

    fixture = org_with_multiple_members_fixture
    await _seed_admin_diff(
        session_maker,
        fixture,
        {
            'schema_version': 6,
            'enable_sub_agents': False,
            'enable_switch_llm_tool': False,
        },
    )
    store = SaasSettingsStore(str(fixture['admin_user_id']))

    with _patched_sessions(async_session_maker):
        loaded = await store.load()
        assert loaded is not None
        assert [t.name for t in loaded.agent_settings.tools or []] == [
            'terminal',
            'file_editor',
            'task_tracker',
            'browser_tool_set',
        ]
        loaded.update({'agent_settings_diff': {'tools': None}})
        await store.store(loaded)
        reloaded = await store.load()

    assert reloaded is not None
    assert reloaded.agent_settings.tools is None
    with session_maker() as session:
        admin = session.get(OrgMember, (fixture['org_id'], fixture['admin_user_id']))
        assert admin is not None
        assert 'enable_sub_agents' not in admin.agent_settings_diff
        assert 'enable_switch_llm_tool' not in admin.agent_settings_diff


@pytest.mark.asyncio
async def test_unversioned_legacy_empty_member_tools_load_as_the_standard_set(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    fixture = org_with_multiple_members_fixture
    await _seed_admin_diff(session_maker, fixture, {'tools': []})
    store = SaasSettingsStore(str(fixture['admin_user_id']))

    with _patched_sessions(async_session_maker):
        loaded = await store.load()

    assert loaded is not None
    assert loaded.agent_settings.tools is None


@pytest.mark.asyncio
@pytest.mark.parametrize('sub_agents', [False, True], ids=['off', 'on'])
async def test_save_over_a_row_from_an_older_sdk_keeps_it_loadable(
    session_maker, async_session_maker, org_with_multiple_members_fixture, sub_agents
):
    """A save writes the current schema, so the older row's switches must not
    outlive it.

    The org and member rows are shaped as enterprise 1.72 left them on a live
    install: schema 6, still carrying both retired switches.
    """

    from openhands.sdk.tool import SUB_AGENT_TOOL_NAME
    from openhands.sdk.tool.defaults import RETIRED_TOOL_SWITCHES, selects_tool

    from storage.org import Org
    from storage.org_member import OrgMember

    fixture = org_with_multiple_members_fixture
    switches = {'enable_sub_agents': sub_agents, 'enable_switch_llm_tool': True}
    with session_maker() as session:
        session.get(Org, fixture['org_id']).agent_settings = {
            'schema_version': 6,
            'agent_kind': 'openhands',
            'enable_sub_agents': False,
            'enable_switch_llm_tool': True,
        }
        session.commit()
    store, loaded = await _load_member(
        session_maker,
        async_session_maker,
        fixture,
        {
            'schema_version': 6,
            'agent_kind': 'openhands',
            'tool_concurrency_limit': 1,
            **switches,
        },
    )
    assert loaded is not None
    loaded.update({'agent_settings_diff': {'tool_concurrency_limit': 3}})

    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        await store.store(loaded)
        reloaded = await store.load()

    assert reloaded is not None
    assert reloaded.agent_settings.tool_concurrency_limit == 3
    tools = reloaded.agent_settings.tools
    assert (
        tools is not None and selects_tool(tools, SUB_AGENT_TOOL_NAME)
    ) is sub_agents
    with session_maker() as session:
        row = session.get(OrgMember, (fixture['org_id'], fixture['member1_user_id']))
        assert row is not None
        assert (
            row.agent_settings_diff['schema_version'] == AGENT_SETTINGS_SCHEMA_VERSION
        )
        assert not set(RETIRED_TOOL_SWITCHES) & set(row.agent_settings_diff)


@pytest.mark.asyncio
@pytest.mark.parametrize('ghost', [{'enabled': True}, {}])
async def test_load_keeps_member_mcp_servers_beside_one_stored_without_an_endpoint(
    session_maker, async_session_maker, org_with_multiple_members_fixture, ghost
):
    """Before SDK 1.61 a server could be stored with neither ``command`` nor
    ``url``. The SDK now rejects one, and the member's other servers must
    still load."""
    _store, loaded = await _load_member(
        session_maker,
        async_session_maker,
        org_with_multiple_members_fixture,
        {
            'schema_version': 9,
            'agent_kind': 'openhands',
            'mcp_config': {'ghost': ghost, 'tracker': {'url': 'https://mcp.example'}},
        },
    )

    assert loaded is not None
    assert list(loaded.agent_settings.mcp_config) == ['tracker']


@pytest.mark.asyncio
async def test_managed_key_helpers_treat_acp_members_as_not_managed(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    """ACP agents make their own model calls, so there is no managed key."""
    from storage.saas_settings_store import ManagedLlmKeyStatus

    store, loaded = await _load_member(
        session_maker, async_session_maker, org_with_multiple_members_fixture, _ACP_ROW
    )
    assert loaded is not None

    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        assert await store.get_current_managed_llm_key() is None
        assert await store.clear_stale_org_level_llm_key_if_managed() is False
        rotation = await store.rotate_managed_llm_key()

    assert rotation.status == ManagedLlmKeyStatus.NOT_MANAGED


_CUSTOM_KEY = 'sk-or-v1-custom-openrouter-key'
_OPENROUTER_LLM = {
    'model': 'openrouter/deepseek/deepseek-chat',
    'base_url': 'https://openrouter.ai/api/v1',
}


async def _seed_custom_member_with_managed_agent_profile(
    async_session_maker, fixture
) -> str:
    """OHE-3852: the admin's slot holds an OpenRouter key (``has_custom``) while
    their active Agent Profile references the managed ``Default`` profile."""
    from openhands.sdk.profiles import (
        OpenHandsAgentProfile,
        save_profile_preserving_identity,
    )
    from sqlalchemy import select, text

    from openhands.app_server.settings.agent_profiles import AgentProfiles
    from storage.org import Org
    from storage.org_member import OrgMember

    agent_profiles = AgentProfiles()
    profile = save_profile_preserving_identity(
        agent_profiles,
        OpenHandsAgentProfile(name='reviewer', llm_profile_ref='Default'),
    )
    async with async_session_maker() as session:
        org = await session.get(Org, fixture['org_id'])
        org.llm_profiles = {
            'profiles': {'OpenRouter': {**_OPENROUTER_LLM, 'api_key': _CUSTOM_KEY}},
            'active': 'OpenRouter',
        }
        org.agent_profiles = agent_profiles.model_dump(
            mode='json', context={'expose_secrets': True}
        )
        member = (
            await session.execute(
                select(OrgMember).where(
                    OrgMember.org_id == fixture['org_id'],
                    OrgMember.user_id == fixture['admin_user_id'],
                )
            )
        ).scalar_one()
        member.llm_api_key = _CUSTOM_KEY
        member.has_custom_llm_api_key = True
        member.agent_settings_diff = {
            'llm': {**_OPENROUTER_LLM, 'api_key': '**********'}
        }
        member.active_agent_profile_id = str(profile.id)
        # Every real install has this row from migration 160; the test template truncates it.
        await session.execute(
            text(
                'INSERT INTO verified_models '
                '(model_name, provider, is_enabled, is_verified, is_free, is_default) '
                "VALUES ('deepseek-v4-flash', 'openhands', true, true, true, true)"
            )
        )
        await session.commit()
    return str(profile.id)


async def _set_admin_managed_key(async_session_maker, fixture, key: str) -> None:
    """Put a managed key in the admin's slot, as a finished start would."""
    from sqlalchemy import select

    from storage.org_member import OrgMember

    async with async_session_maker() as session:
        member = (
            await session.execute(
                select(OrgMember).where(
                    OrgMember.org_id == fixture['org_id'],
                    OrgMember.user_id == fixture['admin_user_id'],
                )
            )
        ).scalar_one()
        member.llm_api_key = key
        member.has_custom_llm_api_key = False
        await session.commit()


async def _read_admin_member(async_session_maker, fixture):
    from sqlalchemy import select

    from storage.org_member import OrgMember

    async with async_session_maker() as session:
        return (
            await session.execute(
                select(OrgMember).where(
                    OrgMember.org_id == fixture['org_id'],
                    OrgMember.user_id == fixture['admin_user_id'],
                )
            )
        ).scalar_one()


@pytest.mark.asyncio
async def test_launch_view_drops_custom_key_from_managed_agent_profile_llm(
    async_session_maker, org_with_multiple_members_fixture
):
    """OHE-3852: a custom (other-provider) member key must never launch the
    managed LLM an Agent Profile references; the launch view leaves it keyless
    for conversation start to attach a managed key."""
    fixture = org_with_multiple_members_fixture
    profile_id = await _seed_custom_member_with_managed_agent_profile(
        async_session_maker, fixture
    )

    loaded = await _launch_settings(
        async_session_maker, fixture['admin_user_id'], litellm=True
    )

    assert loaded is not None
    assert loaded.active_agent_profile_id == profile_id
    assert loaded.agent_settings.llm.model == 'openhands/deepseek-v4-flash'
    assert loaded.agent_settings.llm.api_key is None


def _instance_without_agent_profiles_flag(monkeypatch, deployment_mode: str) -> None:
    """Pin the deployment mode and clear both env forms of the Agent Profiles
    flag, as an install whose admin console toggle is off reports them."""
    from server import constants

    monkeypatch.setattr(constants, 'DEPLOYMENT_MODE', deployment_mode)
    monkeypatch.delenv(
        'OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_AGENT_PROFILES_PAGE', raising=False
    )
    monkeypatch.delenv('ENABLE_AGENT_PROFILES_PAGE', raising=False)


@pytest.mark.asyncio
async def test_self_hosted_launch_skips_activated_profile_when_profiles_are_off(
    async_session_maker, org_with_multiple_members_fixture, monkeypatch
):
    """OHE-3934: once a self-hosted admin turns Agent Profiles off, a launch
    runs the member's composed settings, not the profile they activated while
    the feature was on."""
    _instance_without_agent_profiles_flag(monkeypatch, 'self_hosted')
    fixture = org_with_multiple_members_fixture
    await _seed_custom_member_with_managed_agent_profile(async_session_maker, fixture)

    loaded = await _launch_settings(
        async_session_maker, fixture['admin_user_id'], litellm=True
    )

    assert loaded is not None
    assert loaded.active_agent_profile_id is None
    assert loaded.agent_settings.llm.model == _OPENROUTER_LLM['model']


@pytest.mark.asyncio
async def test_self_hosted_launch_ignores_requested_profile_when_profiles_are_off(
    async_session_maker, org_with_multiple_members_fixture, monkeypatch
):
    """OHE-3934: an explicit ``agent_profile_id`` (Canvas still sends the
    member's active one, automations send theirs) is ignored rather than
    rejected, so launches keep working while the feature is off."""
    _instance_without_agent_profiles_flag(monkeypatch, 'self_hosted')
    fixture = org_with_multiple_members_fixture
    profile_id = await _seed_custom_member_with_managed_agent_profile(
        async_session_maker, fixture
    )

    loaded = await _launch_settings(
        async_session_maker,
        fixture['admin_user_id'],
        litellm=True,
        override_agent_profile_id=profile_id,
    )

    assert loaded is not None
    assert loaded.active_agent_profile_id is None
    assert loaded.agent_settings.llm.model == _OPENROUTER_LLM['model']


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('deployment_mode', 'flag_env'),
    [
        ('cloud', {}),
        (
            'self_hosted',
            {'OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_AGENT_PROFILES_PAGE': 'true'},
        ),
        ('self_hosted', {'ENABLE_AGENT_PROFILES_PAGE': '1'}),
    ],
    ids=['cloud-without-flag', 'self-hosted-structured-flag', 'self-hosted-bare-flag'],
)
async def test_launch_applies_agent_profile_when_profiles_are_on(
    async_session_maker,
    org_with_multiple_members_fixture,
    monkeypatch,
    deployment_mode,
    flag_env,
):
    """OHE-3934: OpenHands Cloud launches profiles without the flag, and a
    self-hosted instance does so once the toggle sets either env form."""
    _instance_without_agent_profiles_flag(monkeypatch, deployment_mode)
    for name, value in flag_env.items():
        monkeypatch.setenv(name, value)
    fixture = org_with_multiple_members_fixture
    profile_id = await _seed_custom_member_with_managed_agent_profile(
        async_session_maker, fixture
    )

    loaded = await _launch_settings(
        async_session_maker, fixture['admin_user_id'], litellm=True
    )

    assert loaded is not None
    assert loaded.active_agent_profile_id == profile_id


@pytest.fixture
def clean_feature_flag_cache():
    """Keep a flag row one test cached out of the launches of the next."""
    from server.services.feature_flag_service import FeatureFlagService

    FeatureFlagService._cache.clear()
    yield
    FeatureFlagService._cache.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('switch_on', 'flag_env'),
    [
        (True, {}),
        (False, {'OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_AGENT_PROFILES_PAGE': 'true'}),
    ],
    ids=['switch-on-env-off', 'switch-off-env-on'],
)
async def test_self_hosted_launch_follows_agent_profiles_switch_over_env(
    async_session_maker,
    org_with_multiple_members_fixture,
    monkeypatch,
    clean_feature_flag_cache,
    switch_on,
    flag_env,
):
    """OHE-4152: once a Super Admin sets the Agent Profiles switch (the
    ENABLE_AGENT_PROFILES database flag), a self-hosted launch follows it,
    whatever the env says."""
    # Arrange
    from storage.feature_flag import FeatureFlag

    _instance_without_agent_profiles_flag(monkeypatch, 'self_hosted')
    for name, value in flag_env.items():
        monkeypatch.setenv(name, value)
    fixture = org_with_multiple_members_fixture
    profile_id = await _seed_custom_member_with_managed_agent_profile(
        async_session_maker, fixture
    )
    async with async_session_maker() as session:
        session.add(FeatureFlag(key='ENABLE_AGENT_PROFILES', enabled=switch_on))
        await session.commit()

    # Act
    loaded = await _launch_settings(
        async_session_maker, fixture['admin_user_id'], litellm=True
    )

    # Assert
    assert loaded is not None
    assert loaded.active_agent_profile_id == (profile_id if switch_on else None)


@pytest.mark.asyncio
async def test_plain_load_keeps_custom_key_for_active_byor_profile(
    async_session_maker, org_with_multiple_members_fixture
):
    """The guard is launch-only: the persisted settings view still carries the
    member's own key for their active BYOR profile."""
    fixture = org_with_multiple_members_fixture
    await _seed_custom_member_with_managed_agent_profile(async_session_maker, fixture)
    store = SaasSettingsStore(str(fixture['admin_user_id']))

    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        loaded = await store.load()

    assert loaded is not None
    assert loaded.agent_settings.llm.model == _OPENROUTER_LLM['model']
    assert loaded.agent_settings.llm.api_key.get_secret_value() == _CUSTOM_KEY


@pytest.mark.asyncio
async def test_rotate_managed_llm_key_replaces_custom_key_for_managed_launch_llm(
    async_session_maker, org_with_multiple_members_fixture
):
    """``replace_custom_key`` mints a managed key over a custom slot, classified
    by the launch LLM rather than the member's BYOR active profile."""
    from openhands.sdk.llm import LLM

    from storage.saas_settings_store import ManagedLlmKeyStatus

    fixture = org_with_multiple_members_fixture
    await _seed_custom_member_with_managed_agent_profile(async_session_maker, fixture)
    store = SaasSettingsStore(str(fixture['admin_user_id']))

    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
        patch(
            'storage.saas_settings_store.LiteLlmManager.delete_key_by_alias',
            new_callable=AsyncMock,
        ),
        patch(
            'storage.saas_settings_store.LiteLlmManager.generate_key',
            new_callable=AsyncMock,
            return_value='sk-managed-minted',
        ) as mock_generate,
    ):
        rotation = await store.rotate_managed_llm_key(
            llm=LLM(model='openhands/deepseek-v4-flash'), replace_custom_key=True
        )

    assert rotation.status == ManagedLlmKeyStatus.ROTATED
    assert rotation.new_key == 'sk-managed-minted'
    mock_generate.assert_awaited_once()
    member = await _read_admin_member(async_session_maker, fixture)
    assert member.has_custom_llm_api_key is False
    assert fixture['decrypt_value'](member._llm_api_key) == 'sk-managed-minted'


@pytest.mark.asyncio
async def test_rotate_managed_llm_key_reuses_key_a_concurrent_start_minted(
    async_session_maker, org_with_multiple_members_fixture
):
    """A start that lost the race to replace the custom key gets the managed key
    the winner persisted instead of rotating it out from under that sandbox."""
    from openhands.sdk.llm import LLM

    from storage.saas_settings_store import ManagedLlmKeyStatus

    fixture = org_with_multiple_members_fixture
    await _seed_custom_member_with_managed_agent_profile(async_session_maker, fixture)
    await _set_admin_managed_key(async_session_maker, fixture, 'sk-managed-by-winner')
    store = SaasSettingsStore(str(fixture['admin_user_id']))

    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
        patch(
            'storage.saas_settings_store.LiteLlmManager.generate_key',
            new_callable=AsyncMock,
        ) as mock_generate,
    ):
        rotation = await store.rotate_managed_llm_key(
            llm=LLM(model='openhands/deepseek-v4-flash'), replace_custom_key=True
        )

    assert rotation.status == ManagedLlmKeyStatus.ROTATED
    assert rotation.new_key == 'sk-managed-by-winner'
    mock_generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_current_managed_llm_key_classifies_by_the_launch_llm(
    async_session_maker, org_with_multiple_members_fixture
):
    """With a BYOR active profile but a managed launch LLM, the member's managed
    slot key is visible only when the launch LLM is passed."""
    from openhands.sdk.llm import LLM

    fixture = org_with_multiple_members_fixture
    await _seed_custom_member_with_managed_agent_profile(async_session_maker, fixture)
    await _set_admin_managed_key(async_session_maker, fixture, 'sk-managed-current')
    store = SaasSettingsStore(str(fixture['admin_user_id']))

    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        by_launch_llm = await store.get_current_managed_llm_key(
            llm=LLM(model='openhands/deepseek-v4-flash')
        )
        by_active_profile = await store.get_current_managed_llm_key()

    assert by_launch_llm == 'sk-managed-current'
    assert by_active_profile is None


@pytest.mark.asyncio
async def test_load_acp_member_while_org_default_profile_is_active(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    """The active ``Default`` profile sets the LLM for the OpenHands agent only."""
    profiles = {
        'profiles': {
            'Default': {'model': 'openhands/claude-sonnet-4-5-20250929'},
        },
        'active': 'Default',
    }
    with patch(
        'storage.saas_settings_store.get_openhands_default_model_name',
        AsyncMock(return_value='claude-sonnet-4-5-20250929'),
    ):
        _, loaded = await _load_member(
            session_maker,
            async_session_maker,
            org_with_multiple_members_fixture,
            _ACP_ROW,
            org_profiles=profiles,
        )

    assert loaded is not None
    assert loaded.agent_settings.agent_kind == 'acp'
    assert loaded.llm_profiles.active == 'Default'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'member_diff, agent_kind, sub_agents',
    [
        # SDK 1.50 (enterprise 1.71 and earlier) kept sub-agents as a switch.
        (
            {'schema_version': 6, 'agent_kind': 'openhands', 'enable_sub_agents': True},
            'openhands',
            True,
        ),
        (
            {
                'schema_version': 6,
                'agent_kind': 'openhands',
                'enable_sub_agents': False,
            },
            'openhands',
            False,
        ),
        # SDK 1.55 (enterprise 1.72) folded the switch into ``tools``.
        (
            {'schema_version': 8, 'agent_kind': 'openhands', 'tools': _SUB_AGENT_TOOLS},
            'openhands',
            True,
        ),
        # ACP rows carried an unused ``llm`` before SDK 1.51, and none from 1.56.
        (
            {
                'schema_version': 6,
                'agent_kind': 'acp',
                'acp_server': 'claude-code',
                'llm': {'model': 'gpt-5.6'},
            },
            'acp',
            False,
        ),
        (_ACP_ROW, 'acp', False),
        # A schema-9 row that kept an older row's switches, and a diff with no
        # schema version: merged over the org's schema-9 dump, the SDK no longer
        # migrates either.
        (
            {
                'schema_version': 9,
                'agent_kind': 'openhands',
                'enable_sub_agents': False,
                'enable_switch_llm_tool': True,
            },
            'openhands',
            False,
        ),
        ({'enable_sub_agents': True}, 'openhands', True),
    ],
    ids=[
        'sdk1.50-sub-agents-on',
        'sdk1.50-sub-agents-off',
        'sdk1.55',
        'sdk1.50-acp',
        'sdk1.56-acp',
        'schema9-with-switches',
        'no-schema-version',
    ],
)
async def test_load_reads_member_rows_saved_by_each_sdk(
    session_maker,
    async_session_maker,
    org_with_multiple_members_fixture,
    member_diff,
    agent_kind,
    sub_agents,
):
    from openhands.sdk.tool import SUB_AGENT_TOOL_NAME
    from openhands.sdk.tool.defaults import selects_tool

    _, loaded = await _load_member(
        session_maker,
        async_session_maker,
        org_with_multiple_members_fixture,
        member_diff,
    )

    assert loaded is not None
    assert loaded.agent_settings.agent_kind == agent_kind
    tools = getattr(loaded.agent_settings, 'tools', None)
    assert (
        tools is not None and selects_tool(tools, SUB_AGENT_TOOL_NAME)
    ) is sub_agents


async def _load_member(
    session_maker, async_session_maker, fixture, member_diff, org_profiles=None
):
    """Store ``member_diff`` as member1's row, then load member1's settings."""
    from storage.org import Org

    with session_maker() as session:
        org = session.get(Org, fixture['org_id'])
        assert org is not None
        if org_profiles is not None:
            org.llm_profiles = org_profiles
        member = next(
            m for m in org.org_members if m.user_id == fixture['member1_user_id']
        )
        member.agent_settings_diff = member_diff
        session.commit()

    store = SaasSettingsStore(str(fixture['member1_user_id']))
    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
    ):
        return store, await store.load()


@pytest.mark.asyncio
async def test_load_with_direct_install_default_still_seeds_default_profile(
    async_session_maker, org_with_multiple_members_fixture
):
    """An install default is a default LLM, so a profile-less org on a
    LiteLLM-off install still gets its Default profile."""
    from storage.org import Org

    fixture = org_with_multiple_members_fixture
    await _seed_litellm_off_member(
        async_session_maker,
        fixture,
        org_llm={'model': 'anthropic/claude-x', 'base_url': None},
        member_key='sk-install',
    )

    await _launch_settings(async_session_maker, fixture['admin_user_id'], litellm=False)

    async with async_session_maker() as session:
        org = await session.get(Org, fixture['org_id'])
    assert set(org.llm_profiles['profiles']) == {'Default'}
    assert org.llm_profiles['profiles']['Default']['model'] == 'anthropic/claude-x'


@pytest.mark.parametrize(
    'org_llm,member_key',
    [
        pytest.param(
            {'model': 'gpt-5.6', 'base_url': None},
            None,
            id='new org on the SDK placeholder',
        ),
        pytest.param(
            {'model': 'anthropic/claude-sonnet-4-5-20250929', 'base_url': None},
            'sk-user',
            id='org whose first LLM was just saved',
        ),
    ],
)
@pytest.mark.asyncio
async def test_load_without_a_default_llm_adds_no_default_profile(
    async_session_maker, org_with_multiple_members_fixture, org_llm, member_key
):
    """With no LiteLLM gateway and no install default there is no default LLM,
    so load() must not add a Default profile nobody created (OHE-3662)."""
    from storage.org import Org

    fixture = org_with_multiple_members_fixture
    await _seed_litellm_off_member(
        async_session_maker, fixture, org_llm=org_llm, member_key=member_key
    )

    loaded = await _launch_settings(
        async_session_maker,
        fixture['admin_user_id'],
        litellm=False,
        install_default=False,
    )

    async with async_session_maker() as session:
        org = await session.get(Org, fixture['org_id'])
    assert loaded is not None
    assert loaded.llm_profiles.profiles == {}
    assert not (org.llm_profiles or {}).get('profiles')


@pytest.mark.asyncio
async def test_saved_placeholder_loads_later_helm_default_with_managed_member_key(
    async_session_maker, org_with_multiple_members_fixture, monkeypatch
):
    """A member who saved settings while the bundled-LiteLLM install had no
    default holds the SDK placeholder; once an admin sets LITELLM_DEFAULT_MODEL
    a plain load() must give them that default with their managed key."""
    from sqlalchemy import select

    from server import constants
    from storage import saas_settings_store
    from storage.org import Org
    from storage.org_member import OrgMember

    proxy_url = 'http://litellm.test:4000'
    monkeypatch.setattr(constants, 'DEPLOYMENT_MODE', 'self_hosted')
    monkeypatch.setattr(constants, 'ENABLE_LEGACY_LITELLM', True)
    monkeypatch.setattr('storage.lite_llm_manager.ENABLE_LEGACY_LITELLM', True)
    monkeypatch.setattr(constants, 'OPENHANDS_LLM_PROVIDER_ROUTE', None)
    monkeypatch.setattr(constants, 'LITE_LLM_API_URL', proxy_url)
    monkeypatch.setattr(saas_settings_store, 'LITE_LLM_API_URL', proxy_url)
    monkeypatch.setattr(constants, 'LITELLM_DEFAULT_MODEL', None)
    for module in ('saas_settings_store', 'user_store', 'org_store'):
        monkeypatch.setattr(f'storage.{module}.a_session_maker', async_session_maker)

    fixture = org_with_multiple_members_fixture
    org_id, user_id = fixture['org_id'], fixture['member1_user_id']
    async with async_session_maker() as session:
        org = await session.get(Org, org_id)
        org.agent_settings = {'llm': {'model': 'gpt-5.6', 'base_url': None}}
        org.llm_profiles = None
        member = (
            await session.execute(
                select(OrgMember).where(
                    OrgMember.org_id == org_id, OrgMember.user_id == user_id
                )
            )
        ).scalar_one()
        member.agent_settings_diff = {}
        member.llm_api_key = 'sk-managed-member'
        member.has_custom_llm_api_key = False
        await session.commit()

    store = SaasSettingsStore(str(user_id))
    settings = await store.load()
    assert settings is not None
    settings.language = 'fr'
    await store.store(settings)

    monkeypatch.setattr(constants, 'LITELLM_DEFAULT_MODEL', 'litellm_proxy/local-model')
    loaded = await SaasSettingsStore(str(user_id)).load()

    assert loaded is not None
    assert loaded.agent_settings.llm.model == 'openhands/local-model'
    assert loaded.agent_settings.llm.base_url == proxy_url
    assert loaded.agent_settings.llm.api_key is not None
    assert loaded.agent_settings.llm.api_key.get_secret_value() == 'sk-managed-member'
    async with async_session_maker() as session:
        org = await session.get(Org, org_id)
    assert not (org.llm_profiles or {}).get('profiles')


def test_model_router_resolves_linked_profile_without_missing_warning():
    """A router's linked profile takes its connection's key and base_url, with
    no false 'missing provider connection' warning on the way."""
    from types import SimpleNamespace

    from storage.saas_settings_store import SaasSettingsStore

    org = SimpleNamespace(
        id=uuid.uuid4(),
        llm_profiles={
            'profiles': {
                'proxied': {
                    'model': 'anthropic/claude-x',
                    'provider_connection_id': 'proxy',
                }
            }
        },
        provider_connections={
            'connections': {
                'proxy': {
                    'id': 'proxy',
                    'display_name': 'Proxy',
                    'api_key': 'sk-proxy',
                    'base_url': 'https://llm-proxy.example.test',
                }
            }
        },
        meta_profiles={
            'profiles': {'router': {'classifier_model': 'proxied'}},
            'active': 'router',
        },
    )
    agent_settings: dict = {}

    with (
        patch('storage.saas_settings_store.is_model_router_enabled', return_value=True),
        patch('openhands.app_server.settings.provider_connections.logger') as log,
    ):
        SaasSettingsStore._apply_org_model_router(
            org, agent_settings, None, SecretStr('sk-settings')
        )

    llm = agent_settings['meta_profile_llms']['proxied']
    assert llm['base_url'] == 'https://llm-proxy.example.test'
    assert llm['api_key'] == 'sk-proxy'
    # The agent server has no copy of the org's connections.
    assert llm['provider_connection_id'] is None
    log.warning.assert_not_called()


@pytest.mark.asyncio
async def test_member_edit_policy_and_revision(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    from fastapi import HTTPException

    from openhands.app_server.settings.settings_editor import SettingsEdit
    from storage.org import Org

    fixture = org_with_multiple_members_fixture
    org_id = fixture['org_id']
    store = SaasSettingsStore(str(fixture['member1_user_id']))
    with session_maker() as session:
        org = session.get(Org, org_id)
        org.conversation_settings = {'max_iterations': 120}
        org.member_settings_denials = {'conversation_settings.max_iterations': ['set']}
        session.commit()
    with (
        patch('storage.saas_settings_store.a_session_maker', async_session_maker),
        patch('storage.org_store.a_session_maker', async_session_maker),
        patch('storage.user_store.a_session_maker', async_session_maker),
    ):
        loaded = await store.load()
        loaded._member_edits = [
            SettingsEdit(
                path=['conversation_settings', 'max_iterations'], op='set', value=50
            )
        ]
        with pytest.raises(HTTPException) as denied:
            await store.store(loaded)
        assert denied.value.status_code == 403
        with session_maker() as session:
            session.get(Org, org_id).member_settings_denials = {}
            session.commit()
        with pytest.raises(HTTPException) as stale:
            await store.store(loaded)
        assert stale.value.status_code == 409
        current = await store.load()
        current._member_edits = loaded._member_edits
        await store.store(current)
        changed = await store.load()
        assert changed.conversation_settings.max_iterations == 50
        changed._member_edits = [
            SettingsEdit(path=['conversation_settings', 'max_iterations'], op='inherit')
        ]
        await store.store(changed)
        assert (await store.load()).conversation_settings.max_iterations == 120

        # An explicit set owns the value, even if it matches today's default.
        current = await store.load()
        current._member_edits = [
            SettingsEdit(
                path=['conversation_settings', 'max_iterations'], op='set', value=120
            )
        ]
        await store.store(current)
        with session_maker() as session:
            session.get(Org, org_id).conversation_settings = {'max_iterations': 150}
            session.commit()
        assert (await store.load()).conversation_settings.max_iterations == 120
        with session_maker() as session:
            session.get(Org, org_id).member_settings_denials = {
                'conversation_settings.max_iterations': ['inherit']
            }
            session.commit()
        legacy = await store.load()
        legacy._submitted_settings = {
            'conversation_settings_diff': {'max_iterations': 150}
        }
        with pytest.raises(HTTPException) as denied:
            await store.store(legacy)
        assert denied.value.status_code == 403


@pytest.mark.asyncio
async def test_agent_save_does_not_pin_an_inherited_sibling(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    from server.routes.org_models import OrgUpdate
    from storage.org import Org
    from storage.org_store import OrgStore

    fixture = org_with_multiple_members_fixture
    with session_maker() as session:
        session.get(Org, fixture['org_id']).agent_settings = {
            'condenser': {'enabled': True, 'max_size': 80},
        }
        session.commit()
    store, loaded = await _load_member(session_maker, async_session_maker, fixture, {})
    loaded.update({'agent_settings_diff': {'condenser': {'enabled': False}}})
    with _patched_sessions(async_session_maker):
        await store.store(loaded)
    with session_maker() as session:
        org = session.get(Org, fixture['org_id'])
        member = next(
            m for m in org.org_members if m.user_id == fixture['member1_user_id']
        )
        assert member.agent_settings_diff['condenser'] == {'enabled': False}
    with _patched_sessions(async_session_maker):
        await OrgStore.update_org(
            fixture['org_id'],
            OrgUpdate(
                agent_settings_diff={'condenser': {'enabled': True, 'max_size': 90}}
            ),
            str(fixture['admin_user_id']),
        )
        loaded = await store.load()
    assert loaded.agent_settings.condenser.enabled is False
    assert loaded.agent_settings.condenser.max_size == 90


@pytest.mark.asyncio
async def test_revisioned_agent_edit_with_top_level_preference(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    from openhands.app_server.settings.settings_editor import SettingsEdit
    from storage.org import Org

    fixture = org_with_multiple_members_fixture
    with session_maker() as session:
        org = session.get(Org, fixture['org_id'])
        org.agent_settings = {'condenser': {'enabled': True, 'max_size': 80}}
        session.commit()
    store, loaded = await _load_member(session_maker, async_session_maker, fixture, {})
    loaded._submitted_settings = {'enable_memory_context': True}
    loaded.update(loaded._submitted_settings)
    loaded._member_edits = [
        SettingsEdit(
            path=['agent_settings', 'condenser', 'enabled'], op='set', value=False
        )
    ]
    with _patched_sessions(async_session_maker):
        await store.store(loaded)
        updated = await store.load()
    assert updated.enable_memory_context is True
    assert updated.agent_settings.condenser.enabled is False
    with session_maker() as session:
        org = session.get(Org, fixture['org_id'])
        member = next(
            m for m in org.org_members if m.user_id == fixture['member1_user_id']
        )
        assert member.agent_settings_diff['condenser'] == {'enabled': False}


@pytest.mark.asyncio
async def test_unrelated_save_preserves_newer_personal_marketplaces(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    from storage.user_settings import UserSettings

    fixture = org_with_multiple_members_fixture
    store, stale = await _load_member(session_maker, async_session_maker, fixture, {})
    with _patched_sessions(async_session_maker):
        current = await store.load()
        current._submitted_settings = {'registered_marketplaces': []}
        current.update(
            {
                'registered_marketplaces': [
                    {'name': 'tools', 'source': 'github:team/tools'}
                ]
            }
        )
        await store.store(current)
        stale.update({'language': 'fr'})
        await store.store(stale)
    with session_maker() as session:
        row = (
            session.query(UserSettings).filter_by(keycloak_user_id=store.user_id).one()
        )
        assert [marketplace['name'] for marketplace in row.registered_marketplaces] == [
            'tools'
        ]
    with _patched_sessions(async_session_maker):
        current = await store.load()
        payload = {'registered_marketplaces': None}
        current._submitted_settings = payload
        current.update(payload)
        await store.store(current)
        assert (await store.load()).registered_marketplaces == []


@pytest.mark.asyncio
async def test_legacy_org_marketplace_does_not_hide_valid_siblings(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    from openhands.app_server.settings.marketplace_composition import (
        load_composed_marketplaces,
    )
    from storage.org import Org
    from storage.saas_settings_store import SaasSettingsStore

    fixture = org_with_multiple_members_fixture
    with session_maker.begin() as session:
        org = session.get(Org, fixture['org_id'])
        org.settings = {
            **org.settings,
            'registered_marketplaces': [
                None,
                {'name': 'tools', 'source': 'github:team/tools'},
            ],
        }
    user_id = str(fixture['admin_user_id'])
    with _patched_sessions(async_session_maker):
        composed = await load_composed_marketplaces(
            user_id, [], SaasSettingsStore(user_id)
        )
    assert any(mp.name == 'tools' and mp.scope == 'org' for mp in composed.inherited)


@pytest.mark.asyncio
async def test_legacy_personal_marketplace_does_not_hide_valid_siblings(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    from storage.user_settings import UserSettings

    fixture = org_with_multiple_members_fixture
    store, _ = await _load_member(session_maker, async_session_maker, fixture, {})
    with session_maker.begin() as session:
        personal = UserSettings(keycloak_user_id=store.user_id)
        personal.registered_marketplaces = [
            {'name': 'broken'},
            {'name': 'tools', 'source': 'github:team/tools'},
        ]
        session.add(personal)
    with _patched_sessions(async_session_maker):
        loaded = await store.load()
    assert [(mp.name, mp.scope) for mp in loaded.registered_marketplaces] == [
        ('tools', 'personal')
    ]


@pytest.mark.asyncio
async def test_agent_edits_replay_tools_and_reset_nested_field(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    from fastapi import HTTPException

    from openhands.app_server.settings.settings_editor import SettingsEdit
    from storage.org import Org

    fixture = org_with_multiple_members_fixture
    org_id = fixture['org_id']
    terminal = {'name': 'terminal', 'params': {}}
    editor = {'name': 'file_editor', 'params': {}}
    tracker = {'name': 'task_tracker', 'params': {}}
    with session_maker() as session:
        session.get(Org, org_id).agent_settings = {
            'schema_version': AGENT_SETTINGS_SCHEMA_VERSION,
            'tools': [terminal],
            'verification': {'critic_enabled': True},
            'condenser': {'enabled': True, 'max_size': 80},
        }
        session.commit()
    store, loaded = await _load_member(session_maker, async_session_maker, fixture, {})
    loaded._member_edits = [
        SettingsEdit(path=['agent_settings', 'tools'], op='extend', value=[editor]),
        SettingsEdit(
            path=['agent_settings', 'verification', 'critic_enabled'],
            op='set',
            value=False,
        ),
        SettingsEdit(
            path=['agent_settings', 'condenser', 'enabled'], op='set', value=False
        ),
    ]
    with _patched_sessions(async_session_maker):
        await store.store(loaded)
        with session_maker() as session:
            org = session.get(Org, org_id)
            org.agent_settings = {
                **org.agent_settings,
                'tools': [terminal, tracker],
                'condenser': {'enabled': True, 'max_size': 90},
            }
            session.commit()
        with pytest.raises(HTTPException) as stale:
            await store.store(loaded)
        assert stale.value.status_code == 409
        current = await store.load()
        assert [tool.name for tool in current.agent_settings.tools] == [
            'terminal',
            'task_tracker',
            'file_editor',
        ]
        assert not current.agent_settings.verification.critic_enabled
        assert not current.agent_settings.condenser.enabled
        assert current.agent_settings.condenser.max_size == 90
        current._member_edits = [
            SettingsEdit(
                path=['agent_settings', 'verification', 'critic_enabled'], op='inherit'
            ),
            SettingsEdit(path=['agent_settings', 'condenser', 'enabled'], op='inherit'),
        ]
        await store.store(current)
        inherited = await store.load()
        assert inherited.agent_settings.verification.critic_enabled
        assert inherited.agent_settings.condenser.enabled

        with session_maker.begin() as session:
            org = session.get(Org, org_id)
            org.agent_settings = {**org.agent_settings, 'tools': None}
        current = await store.load()
        assert 'switch_llm' in [tool.name for tool in current.agent_settings.tools]
        current._member_edits = [
            SettingsEdit(
                path=['agent_settings', 'tools'], op='remove', value=[terminal]
            )
        ]
        await store.store(current)
        current = await store.load()
        assert 'terminal' not in [tool.name for tool in current.agent_settings.tools]


@pytest.mark.asyncio
async def test_legacy_agent_changes_respect_policy(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    from fastapi import HTTPException

    from storage.org import Org

    fixture = org_with_multiple_members_fixture
    with session_maker() as session:
        org = session.get(Org, fixture['org_id'])
        org.member_settings_denials = {
            'agent_settings.tools': ['remove'],
            'agent_settings.condenser.enabled': ['inherit'],
        }
        session.commit()
    store, loaded = await _load_member(session_maker, async_session_maker, fixture, {})
    for agent_patch in (
        {'enable_switch_llm_tool': False},
        {'tools': []},
        {'condenser': {'condenser_kind': 'no_op'}},
        {'condenser': None},
    ):
        item = loaded.model_copy()
        item._submitted_settings = {'agent_settings_diff': agent_patch}
        item.update(item._submitted_settings)
        with (
            _patched_sessions(async_session_maker),
            pytest.raises(HTTPException) as exc,
        ):
            await store.store(item)
        assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_settings_edit_rechecks_membership_after_load(
    session_maker, async_session_maker, org_with_multiple_members_fixture
):
    from fastapi import HTTPException

    from openhands.app_server.settings.settings_editor import SettingsEdit
    from storage.org_member import OrgMember

    fixture = org_with_multiple_members_fixture
    store, loaded = await _load_member(session_maker, async_session_maker, fixture, {})
    loaded._member_edits = [
        SettingsEdit(
            path=['conversation_settings', 'max_iterations'], op='set', value=42
        )
    ]
    with session_maker.begin() as session:
        member = session.get(OrgMember, (fixture['org_id'], fixture['member1_user_id']))
        assert member is not None
        session.delete(member)
    with _patched_sessions(async_session_maker), pytest.raises(HTTPException) as err:
        await store.store(loaded)
    assert err.value.status_code == 403
