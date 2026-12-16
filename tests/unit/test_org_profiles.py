"""Unit and integration tests for organization LLM profiles router."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from openhands.app_server.settings.llm_profiles import (
    MAX_PROFILES_PER_USER,
    LLMProfiles,
    StrictLLM,
)
from openhands.app_server.utils.llm import MASKED_API_KEY
from server.verified_models.verified_model_service import StoredVerifiedModel
from storage.org import Org
from storage.org_member import OrgMember
from storage.role import Role
from storage.saas_settings_store import SaasSettingsStore
from storage.user import User

# Mock the database module before importing the router — matches the
# test_saas_settings_store.py pattern so module-level imports don't try to
# touch a real engine.
with patch('storage.database.a_session_maker'):
    from server.routes.org_profiles import (
        ProfileListResponse,
        ProfileMutationResponse,
        RenameProfileRequest,
        SaveProfileRequest,
        _load_profiles,
        activate_profile,
        delete_profile,
        get_openhands_default_model_name,
        get_profile,
        list_profiles,
        rename_profile,
        save_profile,
    )


@pytest.fixture
def sample_org():
    """Create a sample org for testing."""
    org = MagicMock(spec=Org)
    org.id = uuid.uuid4()
    org.llm_profiles = None
    org.agent_settings = {'llm': {'model': 'gpt-4', 'api_key': 'test-key'}}
    return org


@pytest.fixture
def org_with_profiles():
    """Create an org with existing profiles."""
    org = MagicMock(spec=Org)
    org.id = uuid.uuid4()
    org.llm_profiles = {
        'profiles': {
            'my-profile': {'model': 'claude-3', 'api_key': 'claude-key'},
            'backup': {'model': 'gpt-4o', 'api_key': 'openai-key'},
        },
        'active': 'my-profile',
    }
    org.agent_settings = {'llm': {'model': 'gpt-4', 'api_key': 'test-key'}}
    return org


class TestLoadProfiles:
    """Test the _load_profiles helper function."""

    def test_load_profiles_empty(self, sample_org):
        """Test loading profiles when org has none."""
        profiles = _load_profiles(sample_org)
        assert isinstance(profiles, LLMProfiles)
        assert profiles.active is None
        assert len(profiles.summaries()) == 0

    def test_load_profiles_with_data(self, org_with_profiles):
        """Test loading profiles when org has existing profiles."""
        profiles = _load_profiles(org_with_profiles)
        assert isinstance(profiles, LLMProfiles)
        assert profiles.active == 'my-profile'
        summaries = profiles.summaries()
        assert len(summaries) == 2
        names = [s['name'] for s in summaries]
        assert 'my-profile' in names
        assert 'backup' in names

    def test_load_profiles_invalid_data(self, sample_org):
        """Test loading profiles when org has invalid data."""
        sample_org.llm_profiles = {'invalid': 'data'}
        profiles = _load_profiles(sample_org)
        # Should return empty profiles on parse error
        assert isinstance(profiles, LLMProfiles)


class TestProfileListResponse:
    """Test ProfileListResponse model."""

    def test_empty_list(self):
        """Test empty profile list response."""
        response = ProfileListResponse(profiles=[], active_profile=None)
        assert response.profiles == []
        assert response.active_profile is None

    def test_with_profiles(self):
        """Test profile list response with data."""
        from server.routes.org_profiles import ProfileInfo

        profiles = [
            ProfileInfo(name='test', model='gpt-4', base_url=None, api_key_set=True),
        ]
        response = ProfileListResponse(profiles=profiles, active_profile='test')
        assert len(response.profiles) == 1
        assert response.active_profile == 'test'


class TestProfileMutationResponse:
    """Test ProfileMutationResponse model."""

    def test_create_response(self):
        """Test creating a mutation response."""
        response = ProfileMutationResponse(
            name='new-profile', message="Profile 'new-profile' saved"
        )
        assert response.name == 'new-profile'
        assert 'saved' in response.message


class TestSaveProfileRequest:
    """Test SaveProfileRequest model."""

    def test_default_values(self):
        """Test default values for save request."""
        request = SaveProfileRequest()
        assert request.include_secrets is True
        assert request.llm is None

    def test_with_llm(self):
        """Test save request with LLM config."""
        request = SaveProfileRequest(
            include_secrets=False, llm=StrictLLM(model='gpt-4')
        )
        assert request.include_secrets is False
        assert request.llm is not None
        assert request.llm.model == 'gpt-4'


class TestRenameProfileRequest:
    """Test RenameProfileRequest model."""

    def test_valid_name(self):
        """Test valid rename request."""
        request = RenameProfileRequest(new_name='new-name')
        assert request.new_name == 'new-name'

    def test_name_validation(self):
        """Test name length validation."""
        # Should accept reasonable names
        request = RenameProfileRequest(new_name='a' * 64)
        assert len(request.new_name) == 64

        # Should reject empty names (min_length=1)
        with pytest.raises(ValueError):
            RenameProfileRequest(new_name='')

        # Should reject too-long names (max_length=64, matching the SDK's
        # PROFILE_NAME_PATTERN enforced by rename_llm_profile).
        with pytest.raises(ValueError):
            RenameProfileRequest(new_name='a' * 65)

    def test_name_pattern_validation(self):
        """new_name must satisfy PROFILE_NAME_PATTERN, matching what
        rename_llm_profile actually enforces (else this 422s deep in the
        handler instead of at the request-schema boundary)."""
        with pytest.raises(ValueError):
            RenameProfileRequest(new_name='has a space')
        with pytest.raises(ValueError):
            RenameProfileRequest(new_name='has/slash')


# ── Integration tests ──────────────────────────────────────────────────────
#
# Exercise the route handlers end-to-end against a real Org +
# OrgMember row. They verify the new ``SELECT FOR UPDATE`` transaction helper
# round-trips correctly, the activate handler writes both the org marker and
# the member diff atomically, and the exception-to-HTTP mapping for the
# 404/409 paths.

ORG_ID = uuid.UUID('5594c7b6-f959-4b81-92e9-b09c206f5081')
ADMIN_USER_ID = uuid.UUID('5594c7b6-f959-4b81-92e9-b09c206f5082')


@pytest.fixture
def seeded_org(session_maker):
    """Create a personal-org-shaped row with one admin member."""
    with session_maker() as session:
        session.add(Role(id=10, name='member', rank=3))
        session.add(
            Org(
                id=ORG_ID,
                name='profile-test-org',
                org_version=1,
                enable_proactive_conversation_starters=True,
            )
        )
        session.add(
            User(
                id=ADMIN_USER_ID,
                current_org_id=ORG_ID,
                user_consents_to_analytics=True,
            )
        )
        session.add(
            OrgMember(
                org_id=ORG_ID,
                user_id=ADMIN_USER_ID,
                role_id=10,
                llm_api_key='initial-key',
                agent_settings_diff={
                    'llm': {'model': 'before-activate', 'base_url': None},
                },
                conversation_settings_diff={},
                status='active',
            )
        )
        session.commit()
    return {'org_id': ORG_ID, 'admin_user_id': ADMIN_USER_ID}


@pytest.fixture
def patch_route_db(async_session_maker, seeded_org):
    """Wire the router's db session + OrgService.get_org_by_id to the test
    database fixture so direct handler calls hit the real schema. ``get_org_by_id``
    is patched (rather than seeding the full membership graph) because its
    inner OrgMemberStore call opens sessions outside ``async_session_maker``.
    """
    org_id = seeded_org['org_id']

    async def _fake_get_org(org_id, user_id):  # noqa: ARG001
        async with async_session_maker() as session:
            result = await session.execute(select(Org).where(Org.id == org_id))
            return result.scalars().first()

    with (
        patch(
            'server.routes.org_profiles.a_session_maker',
            async_session_maker,
        ),
        patch(
            'server.routes.org_profiles.OrgService.get_org_by_id',
            side_effect=_fake_get_org,
        ),
    ):
        yield org_id


async def _read_org(async_session_maker, org_id):
    async with async_session_maker() as session:
        result = await session.execute(select(Org).where(Org.id == org_id))
        return result.scalars().first()


async def _read_member(async_session_maker, org_id, user_id):
    # ``user_id`` accepts either str or UUID — coerce so the uuid column gets a UUID.
    user_uuid = user_id if isinstance(user_id, uuid.UUID) else uuid.UUID(user_id)
    async with async_session_maker() as session:
        result = await session.execute(
            select(OrgMember).where(
                OrgMember.org_id == org_id, OrgMember.user_id == user_uuid
            )
        )
        return result.scalars().first()


class TestProfileLifecycleIntegration:
    """Round-trip CRUD against a real Org row."""

    @pytest.mark.parametrize('route', ['proxy', 'direct'])
    @pytest.mark.parametrize('stored_default', [False, True])
    @pytest.mark.parametrize('activated', ['Default', 'pinned'])
    async def test_activation_keeps_deployment_default_live(
        self,
        async_session_maker,
        patch_route_db,
        monkeypatch,
        route,
        stored_default,
        activated,
    ):
        from server import constants

        monkeypatch.setattr(constants, 'DEPLOYMENT_MODE', 'self_hosted')
        monkeypatch.setattr(constants, 'LITE_LLM_API_URL', 'http://litellm.test:4000')
        monkeypatch.setattr(constants, 'OPENHANDS_LLM_PROVIDER_ROUTE', route)
        monkeypatch.setattr(constants, 'LITELLM_DEFAULT_MODEL', 'litellm_proxy/old')
        monkeypatch.setattr(constants, 'OPENHANDS_DEFAULT_LLM_MODEL', 'openai/old')
        monkeypatch.setattr(
            constants, 'OPENHANDS_DEFAULT_LLM_BASE_URL', 'https://old.example/v1'
        )
        org_id = patch_route_db
        async with async_session_maker() as session:
            org = await session.get(Org, org_id)
            profiles = {
                'pinned': {
                    'model': 'openai/pinned',
                    'base_url': 'https://pinned.example/v1',
                }
            }
            if stored_default:
                profiles['Default'] = {'model': 'openhands/old'}
            org.llm_profiles = {'profiles': profiles, 'active': 'pinned'}
            await session.commit()

        with patch(
            'storage.org_store.OrgStore._ensure_managed_llm_key_for_user', AsyncMock()
        ):
            activation = await activate_profile(
                org_id=org_id, name=activated, user_id=str(ADMIN_USER_ID)
            )
        assert activation.llm['model'] == (
            'openai/pinned'
            if activated == 'pinned'
            else 'openhands/old'
            if route == 'proxy'
            else 'openai/old'
        )

        monkeypatch.setattr(constants, 'LITELLM_DEFAULT_MODEL', 'litellm_proxy/new')
        monkeypatch.setattr(constants, 'OPENHANDS_DEFAULT_LLM_MODEL', 'openai/new')
        monkeypatch.setattr(
            constants, 'OPENHANDS_DEFAULT_LLM_BASE_URL', 'https://new.example/v1'
        )
        default = await get_profile(
            org_id=org_id, name='Default', user_id=str(ADMIN_USER_ID)
        )
        assert default.llm['model'] == (
            'openhands/new' if route == 'proxy' else 'openai/new'
        )
        assert default.llm['base_url'] == (
            'http://litellm.test:4000' if route == 'proxy' else 'https://new.example/v1'
        )
        listing = await list_profiles(org_id=org_id, user_id=str(ADMIN_USER_ID))
        assert listing.active_profile == activated
        pinned = await get_profile(
            org_id=org_id, name='pinned', user_id=str(ADMIN_USER_ID)
        )
        assert pinned.llm['model'] == 'openai/pinned'

    async def test_explicit_default_edit_without_url_preserves_the_selected_model(
        self,
        patch_route_db,
        monkeypatch,
    ):
        from server import constants

        monkeypatch.setattr(constants, 'DEPLOYMENT_MODE', 'self_hosted')
        monkeypatch.setattr(constants, 'OPENHANDS_LLM_PROVIDER_ROUTE', 'proxy')
        monkeypatch.setattr(constants, 'LITE_LLM_API_URL', 'http://litellm.test:4000')
        monkeypatch.setattr(
            constants, 'LITELLM_DEFAULT_MODEL', 'litellm_proxy/deployment'
        )
        org_id = patch_route_db
        await save_profile(
            org_id=org_id,
            name='Default',
            user_id=str(ADMIN_USER_ID),
            request=SaveProfileRequest(
                llm=StrictLLM(model='openhands/chosen', temperature=0.3)
            ),
        )
        monkeypatch.setattr(constants, 'LITELLM_DEFAULT_MODEL', 'litellm_proxy/changed')
        default = await get_profile(
            org_id=org_id, name='Default', user_id=str(ADMIN_USER_ID)
        )
        assert default.llm['model'] == 'openhands/chosen'
        assert default.llm['base_url'] == 'http://litellm.test:4000'
        assert default.llm['temperature'] == 0.3

    @pytest.mark.asyncio
    async def test_save_then_list_persists_profile(
        self, async_session_maker, patch_route_db
    ):
        org_id = patch_route_db

        await save_profile(
            org_id=org_id,
            name='work',
            request=SaveProfileRequest(
                llm=StrictLLM(model='anthropic/claude-3-5-sonnet')
            ),
            user_id=str(ADMIN_USER_ID),
        )

        listing = await list_profiles(org_id=org_id, user_id=str(ADMIN_USER_ID))
        assert [p.name for p in listing.profiles] == ['work']
        assert listing.profiles[0].model == 'anthropic/claude-3-5-sonnet'
        assert listing.active_profile is None

    @pytest.mark.asyncio
    async def test_default_model_resolver_ignores_disabled_rows(
        self, async_session_maker
    ):
        async with async_session_maker() as session:
            session.add(
                StoredVerifiedModel(
                    model_name='disabled-default',
                    provider='openhands',
                    is_enabled=False,
                    is_verified=True,
                    is_free=True,
                    is_default=True,
                )
            )
            await session.commit()

            assert await get_openhands_default_model_name(session) is None

    @pytest.mark.asyncio
    async def test_default_profile_lists_current_verified_default_without_rewrite(
        self, async_session_maker, patch_route_db
    ):
        org_id = patch_route_db
        async with async_session_maker() as session:
            org = await session.get(Org, org_id)
            assert org is not None
            org.llm_profiles = {
                'profiles': {
                    'Default': {'model': 'openhands/stale-default'},
                    'Pinned': {'model': 'anthropic/claude-3-5-sonnet'},
                },
                'active': 'Default',
            }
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

        listing = await list_profiles(org_id=org_id, user_id=str(ADMIN_USER_ID))
        models = {profile.name: profile.model for profile in listing.profiles}
        assert models['Default'] == 'openhands/gpt-5.2'
        assert models['Pinned'] == 'anthropic/claude-3-5-sonnet'

        async with async_session_maker() as session:
            old_default = (
                await session.execute(
                    select(StoredVerifiedModel).where(
                        StoredVerifiedModel.model_name == 'gpt-5.2'
                    )
                )
            ).scalar_one()
            old_default.is_default = False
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

        listing = await list_profiles(org_id=org_id, user_id=str(ADMIN_USER_ID))
        models = {profile.name: profile.model for profile in listing.profiles}
        assert models['Default'] == 'openhands/minimax-m2.5'
        assert models['Pinned'] == 'anthropic/claude-3-5-sonnet'

        async with async_session_maker() as session:
            org = await session.get(Org, org_id)
            assert org is not None
            assert org.llm_profiles['profiles']['Default']['model'] == (
                'openhands/stale-default'
            )

    @pytest.mark.asyncio
    async def test_default_profile_ignores_disabled_verified_default(
        self, async_session_maker, patch_route_db
    ):
        org_id = patch_route_db
        async with async_session_maker() as session:
            org = await session.get(Org, org_id)
            assert org is not None
            org.llm_profiles = {
                'profiles': {
                    'Pinned': {'model': 'anthropic/claude-3-5-sonnet'},
                },
                'active': None,
            }
            session.add(
                StoredVerifiedModel(
                    model_name='gpt-5.2',
                    provider='openhands',
                    is_enabled=False,
                    is_verified=True,
                    is_free=True,
                    is_default=True,
                )
            )
            await session.commit()

        listing = await list_profiles(org_id=org_id, user_id=str(ADMIN_USER_ID))
        models = {profile.name: profile.model for profile in listing.profiles}
        assert 'Default' not in models
        assert models['Pinned'] == 'anthropic/claude-3-5-sonnet'

    @pytest.mark.asyncio
    async def test_bundled_proxy_default_listed_by_openhands_name(
        self, async_session_maker, patch_route_db, monkeypatch
    ):
        """Self-hosted: a stored ``litellm_proxy/<route>`` Default on the
        bundled proxy lists as ``openhands/<route>`` even with no DB-backed
        OpenHands default, and keeps its base_url.
        """
        from server import constants

        proxy_url = 'http://litellm.test:4000'
        monkeypatch.setattr(constants, 'DEPLOYMENT_MODE', 'self_hosted')
        monkeypatch.setattr(constants, 'LITE_LLM_API_URL', proxy_url)
        org_id = patch_route_db
        async with async_session_maker() as session:
            org = await session.get(Org, org_id)
            assert org is not None
            org.llm_profiles = {
                'profiles': {
                    'Default': {
                        'model': 'litellm_proxy/claude-sonnet-4-5-20250929',
                        'base_url': proxy_url,
                    },
                },
                'active': 'Default',
            }
            await session.commit()

        listing = await list_profiles(org_id=org_id, user_id=str(ADMIN_USER_ID))
        models = {profile.name: profile.model for profile in listing.profiles}
        assert models == {'Default': 'openhands/claude-sonnet-4-5-20250929'}
        assert listing.active_profile == 'Default'

        detail = await get_profile(
            org_id=org_id, name='Default', user_id=str(ADMIN_USER_ID)
        )
        assert detail.llm['model'] == 'openhands/claude-sonnet-4-5-20250929'
        assert detail.llm['base_url'] == proxy_url

    @pytest.mark.asyncio
    async def test_default_profile_cleared_when_db_default_disabled(
        self, async_session_maker, patch_route_db
    ):
        """A persisted ``Default`` whose DB row is disabled must not linger.

        Starts with a live OpenHands DB default (so ``Default`` materializes)
        and a concrete user profile, then disables the only default row. The
        logical ``Default`` pointer has no target, so it must disappear from
        the listing and the stored snapshot must not be rewritten — while the
        concrete user profile survives.
        """
        org_id = patch_route_db
        async with async_session_maker() as session:
            org = await session.get(Org, org_id)
            assert org is not None
            org.llm_profiles = {
                'profiles': {
                    'Default': {'model': 'openhands/stale-default'},
                    'Pinned': {'model': 'anthropic/claude-3-5-sonnet'},
                },
                'active': 'Default',
            }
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

        # With a live default, Default materializes to the concrete DB model.
        listing = await list_profiles(org_id=org_id, user_id=str(ADMIN_USER_ID))
        models = {profile.name: profile.model for profile in listing.profiles}
        assert models['Default'] == 'openhands/gpt-5.2'
        assert models['Pinned'] == 'anthropic/claude-3-5-sonnet'

        # Disable the only enabled OpenHands default row.
        async with async_session_maker() as session:
            row = (
                await session.execute(
                    select(StoredVerifiedModel).where(
                        StoredVerifiedModel.model_name == 'gpt-5.2'
                    )
                )
            ).scalar_one()
            row.is_enabled = False
            await session.commit()

        listing = await list_profiles(org_id=org_id, user_id=str(ADMIN_USER_ID))
        models = {profile.name: profile.model for profile in listing.profiles}
        # The logical Default is gone (no target), but the concrete user
        # profile is preserved, and active no longer points at a stale model.
        assert 'Default' not in models
        assert models['Pinned'] == 'anthropic/claude-3-5-sonnet'
        assert listing.active_profile != 'Default'

        # The stored snapshot is not rewritten — only the live view dropped it.
        async with async_session_maker() as session:
            org = await session.get(Org, org_id)
            assert org is not None
            assert (
                org.llm_profiles['profiles']['Default']['model']
                == 'openhands/stale-default'
            )

    @pytest.mark.asyncio
    async def test_activating_default_uses_current_verified_default(
        self, async_session_maker, patch_route_db
    ):
        org_id = patch_route_db
        async with async_session_maker() as session:
            org = await session.get(Org, org_id)
            assert org is not None
            org.llm_profiles = {
                'profiles': {'Default': {'model': 'openhands/stale-default'}},
                'active': 'Default',
            }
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

        # Activating the managed ``Default`` mints a managed key for the member
        # (the profile is managed even though the org's default
        # ``agent_settings.llm`` is not), so stub the LiteLLM manager.
        with patch.multiple(
            'storage.lite_llm_manager.LiteLlmManager',
            verify_existing_key=AsyncMock(return_value=True),
            verify_key=AsyncMock(return_value=True),
            delete_key_by_alias=AsyncMock(),
            generate_key=AsyncMock(return_value='fresh-managed-key'),
        ):
            await activate_profile(
                org_id=org_id, name='Default', user_id=str(ADMIN_USER_ID)
            )
        member = await _read_member(async_session_maker, org_id, ADMIN_USER_ID)
        assert member.agent_settings_diff['llm']['model'] == 'openhands/minimax-m2.5'

    async def test_list_includes_provider_connection_id(
        self, async_session_maker, patch_route_db
    ):
        org_id = patch_route_db
        # The save route accepts only a link to an existing connection.
        async with async_session_maker() as session:
            org = await session.get(Org, org_id)
            org.provider_connections = {
                'connections': {
                    'conn-1': {
                        'id': 'conn-1',
                        'display_name': 'Conn',
                        'api_key': 'sk-conn',
                    }
                }
            }
            await session.commit()

        await save_profile(
            org_id=org_id,
            name='linked',
            request=SaveProfileRequest(
                llm=StrictLLM(
                    model='openai/gpt-4o',
                    provider_connection_id='conn-1',
                )
            ),
            user_id=str(ADMIN_USER_ID),
        )

        listing = await list_profiles(org_id=org_id, user_id=str(ADMIN_USER_ID))

        assert [p.name for p in listing.profiles] == ['linked']
        assert listing.profiles[0].provider_connection_id == 'conn-1'

    @pytest.mark.asyncio
    async def test_get_profile_returns_details_without_secret(
        self, async_session_maker, patch_route_db
    ):
        org_id = patch_route_db

        await save_profile(
            org_id=org_id,
            name='work',
            request=SaveProfileRequest(
                llm=StrictLLM(
                    model='anthropic/claude-3-5-sonnet',
                    api_key='secret-value',
                )
            ),
            user_id=str(ADMIN_USER_ID),
        )

        detail = await get_profile(
            org_id=org_id, name='work', user_id=str(ADMIN_USER_ID)
        )
        assert detail.name == 'work'
        assert detail.llm['model'] == 'anthropic/claude-3-5-sonnet'
        # ``expose_secrets=False`` on the response masks the secret rather
        # than dropping it (so the response shape is stable). Just confirm
        # the raw value never leaks back.
        assert detail.llm.get('api_key') != 'secret-value'

    @pytest.mark.asyncio
    async def test_delete_removes_profile_and_repeat_returns_404(
        self, async_session_maker, patch_route_db
    ):
        org_id = patch_route_db

        await save_profile(
            org_id=org_id,
            name='gone',
            request=SaveProfileRequest(llm=StrictLLM(model='openai/gpt-4o')),
            user_id=str(ADMIN_USER_ID),
        )
        await delete_profile(org_id=org_id, name='gone', user_id=str(ADMIN_USER_ID))

        listing = await list_profiles(org_id=org_id, user_id=str(ADMIN_USER_ID))
        assert listing.profiles == []

        with pytest.raises(HTTPException) as exc:
            await delete_profile(org_id=org_id, name='gone', user_id=str(ADMIN_USER_ID))
        assert exc.value.status_code == 404


class TestProfileErrorPaths:
    """Exception-to-HTTP mapping for the mutating endpoints."""

    @pytest.mark.asyncio
    async def test_save_raises_409_at_profile_limit(
        self, async_session_maker, patch_route_db
    ):
        org_id = patch_route_db
        # Fill to the cap, then attempt a new name.
        for i in range(MAX_PROFILES_PER_USER):
            await save_profile(
                org_id=org_id,
                name=f'p{i}',
                request=SaveProfileRequest(llm=StrictLLM(model=f'openai/m-{i}')),
                user_id=str(ADMIN_USER_ID),
            )

        with pytest.raises(HTTPException) as exc:
            await save_profile(
                org_id=org_id,
                name='overflow',
                request=SaveProfileRequest(llm=StrictLLM(model='openai/m-x')),
                user_id=str(ADMIN_USER_ID),
            )
        assert exc.value.status_code == 409

    @pytest.mark.asyncio
    async def test_rename_raises_409_on_name_collision(
        self, async_session_maker, patch_route_db
    ):
        org_id = patch_route_db

        for name in ('a', 'b'):
            await save_profile(
                org_id=org_id,
                name=name,
                request=SaveProfileRequest(llm=StrictLLM(model=f'openai/{name}')),
                user_id=str(ADMIN_USER_ID),
            )

        with pytest.raises(HTTPException) as exc:
            await rename_profile(
                org_id=org_id,
                name='a',
                request=RenameProfileRequest(new_name='b'),
                user_id=str(ADMIN_USER_ID),
            )
        assert exc.value.status_code == 409

    @pytest.mark.asyncio
    async def test_activate_raises_404_for_unknown_profile(
        self, async_session_maker, patch_route_db
    ):
        org_id = patch_route_db

        with pytest.raises(HTTPException) as exc:
            await activate_profile(
                org_id=org_id, name='missing', user_id=str(ADMIN_USER_ID)
            )
        assert exc.value.status_code == 404


async def _set_org_agent_settings(async_session_maker, org_id, agent_settings):
    async with async_session_maker() as session:
        result = await session.execute(select(Org).where(Org.id == org_id))
        org = result.scalars().first()
        org.agent_settings = agent_settings
        await session.commit()


class TestSaveApiKeyPreservation:
    """No-new-key saves must not clobber a profile's stored api_key."""

    @pytest.mark.asyncio
    async def test_managed_profile_does_not_persist_api_key(
        self, async_session_maker, patch_route_db
    ):
        org_id = patch_route_db

        await save_profile(
            org_id=org_id,
            name='managed',
            request=SaveProfileRequest(
                llm=StrictLLM(
                    model='openhands/gemini-3-pro-preview',
                    api_key='sk-managed-key',
                ),
                include_secrets=True,
            ),
            user_id=str(ADMIN_USER_ID),
        )

        org = await _read_org(async_session_maker, org_id)
        assert _load_profiles(org).require('managed').api_key is None

    @pytest.mark.asyncio
    async def test_snapshot_save_with_preserve_flag_keeps_existing_key(
        self, async_session_maker, patch_route_db
    ):
        """The UI edit-save snapshots org defaults (active key included);
        the flag keeps the profile's own key while the snapshot's model lands.
        """
        org_id = patch_route_db
        await _set_org_agent_settings(
            async_session_maker,
            org_id,
            {'llm': {'model': 'openai/gpt-4o', 'api_key': 'org-active-key'}},
        )
        await save_profile(
            org_id=org_id,
            name='work',
            request=SaveProfileRequest(
                llm=StrictLLM(
                    model='anthropic/claude-3-5-sonnet', api_key='profile-key'
                )
            ),
            user_id=str(ADMIN_USER_ID),
        )

        await save_profile(
            org_id=org_id,
            name='work',
            request=SaveProfileRequest(preserve_existing_api_key=True),
            user_id=str(ADMIN_USER_ID),
        )

        org = await _read_org(async_session_maker, org_id)
        saved = _load_profiles(org).get('work')
        assert saved.model == 'openai/gpt-4o'
        assert saved.api_key.get_secret_value() == 'profile-key'

    @pytest.mark.asyncio
    async def test_snapshot_save_without_flag_keeps_snapshot_key(
        self, async_session_maker, patch_route_db
    ):
        """Counter-test: a plain snapshot save still captures the org key."""
        org_id = patch_route_db
        await _set_org_agent_settings(
            async_session_maker,
            org_id,
            {'llm': {'model': 'openai/gpt-4o', 'api_key': 'org-active-key'}},
        )
        await save_profile(
            org_id=org_id,
            name='work',
            request=SaveProfileRequest(
                llm=StrictLLM(
                    model='anthropic/claude-3-5-sonnet', api_key='profile-key'
                )
            ),
            user_id=str(ADMIN_USER_ID),
        )

        await save_profile(
            org_id=org_id,
            name='work',
            request=SaveProfileRequest(),
            user_id=str(ADMIN_USER_ID),
        )

        org = await _read_org(async_session_maker, org_id)
        saved = _load_profiles(org).get('work')
        assert saved.api_key.get_secret_value() == 'org-active-key'

    @pytest.mark.asyncio
    async def test_snapshot_save_with_preserve_flag_keeps_profile_keyless(
        self, async_session_maker, patch_route_db
    ):
        """A keyless profile must not silently inherit the org's active key."""
        org_id = patch_route_db
        await _set_org_agent_settings(
            async_session_maker,
            org_id,
            {'llm': {'model': 'openai/gpt-4o', 'api_key': 'org-active-key'}},
        )
        await save_profile(
            org_id=org_id,
            name='keyless',
            request=SaveProfileRequest(llm=StrictLLM(model='openai/gpt-4o')),
            user_id=str(ADMIN_USER_ID),
        )

        await save_profile(
            org_id=org_id,
            name='keyless',
            request=SaveProfileRequest(preserve_existing_api_key=True),
            user_id=str(ADMIN_USER_ID),
        )

        org = await _read_org(async_session_maker, org_id)
        assert _load_profiles(org).get('keyless').api_key is None

    @pytest.mark.asyncio
    async def test_explicit_llm_without_key_preserves_stored_key(
        self, async_session_maker, patch_route_db
    ):
        """GET→edit→POST round-trips null the key; the update must keep the
        stored one (parity with the personal profiles route)."""
        org_id = patch_route_db
        await save_profile(
            org_id=org_id,
            name='work',
            request=SaveProfileRequest(
                llm=StrictLLM(model='openai/gpt-4o', api_key='stored-key')
            ),
            user_id=str(ADMIN_USER_ID),
        )

        await save_profile(
            org_id=org_id,
            name='work',
            request=SaveProfileRequest(
                llm=StrictLLM(model='anthropic/claude-3-5-sonnet')
            ),
            user_id=str(ADMIN_USER_ID),
        )

        org = await _read_org(async_session_maker, org_id)
        saved = _load_profiles(org).get('work')
        assert saved.model == 'anthropic/claude-3-5-sonnet'
        assert saved.api_key.get_secret_value() == 'stored-key'

    @pytest.mark.asyncio
    async def test_explicit_llm_with_new_key_replaces_stored_key(
        self, async_session_maker, patch_route_db
    ):
        """Counter-test: an intentionally supplied key still wins."""
        org_id = patch_route_db
        await save_profile(
            org_id=org_id,
            name='work',
            request=SaveProfileRequest(
                llm=StrictLLM(model='openai/gpt-4o', api_key='old-key')
            ),
            user_id=str(ADMIN_USER_ID),
        )

        await save_profile(
            org_id=org_id,
            name='work',
            request=SaveProfileRequest(
                llm=StrictLLM(model='openai/gpt-4o', api_key='new-key')
            ),
            user_id=str(ADMIN_USER_ID),
        )

        org = await _read_org(async_session_maker, org_id)
        assert _load_profiles(org).get('work').api_key.get_secret_value() == 'new-key'


# OHE-4372: synthetic, non-credential headers. ``P`` lives only on the edited
# profile, ``O`` on the org defaults the UI form snapshots, ``X`` on a bystander.
_P = {'X-Synthetic-Profile': 'profile-only'}
_O = {'X-Synthetic-Org-Default': 'org-default'}
_X = {'X-Synthetic-Other': 'other-profile'}
_GW_A, _GW_B = 'https://gw-a.invalid/v1', 'https://gw-b.invalid/v1'
# The exact body the org Settings → LLM edit form POSTs (``llm`` omitted).
_UI_EDIT_BODY = {
    'include_secrets': True,
    'preserve_existing_api_key': True,
    'preserve_existing_extra_headers': True,
}


async def _create_connections(async_session_maker, org_id, user_id, n=2):
    from server.routes.org_provider_connections import (
        ProviderConnectionCreateRequest,
        create_provider_connection,
    )

    async def _fake_get_org(org_id, user_id):  # noqa: ARG001
        async with async_session_maker() as session:
            result = await session.execute(select(Org).where(Org.id == org_id))
            return result.scalars().first()

    with (
        patch(
            'server.routes.org_provider_connections.a_session_maker',
            async_session_maker,
        ),
        patch(
            'server.routes.org_provider_connections.OrgService.get_org_by_id',
            side_effect=_fake_get_org,
        ),
    ):
        return [
            (
                await create_provider_connection(
                    org_id=org_id,
                    request=ProviderConnectionCreateRequest(
                        display_name=f'Synthetic {i}',
                        api_key=f'sk-synthetic-{i}',
                        base_url=f'https://conn-{i}.invalid/v1',
                    ),
                    user_id=user_id,
                )
            ).id
            for i in range(n)
        ]


class TestSaveExtraHeadersPreservation:
    """Editing a profile from org Settings → LLM keeps the profile's own
    ``extra_headers`` while its destination is unchanged (OHE-4372)."""

    # (stored profile, org defaults the UI patched, expected headers). Strings
    # 'A' / 'B' in ``provider_connection_id`` name the two connections.
    @pytest.mark.parametrize(
        'stored,defaults,expected',
        [
            pytest.param(
                {'model': 'openai/gpt-4o', 'base_url': _GW_A, 'extra_headers': _P},
                {'model': 'openai/gpt-4o-mini', 'base_url': _GW_A + '/'},
                _P,
                id='same-provider-model-edit-keeps',
            ),
            pytest.param(
                {'model': 'openai/gpt-4o', 'extra_headers': _P},
                {'model': 'openai/gpt-4o', 'temperature': 0.2},
                _P,
                id='same-destination-token-edit-keeps',
            ),
            pytest.param(
                {
                    'model': 'openai/gpt-4o',
                    'provider_connection_id': 'A',
                    'extra_headers': _P,
                },
                {'model': 'openai/gpt-4o-mini', 'provider_connection_id': 'A'},
                _P,
                id='linked-same-connection-keeps',
            ),
            pytest.param(
                {'model': 'openai/gpt-4o', 'extra_headers': None},
                {'model': 'openai/gpt-4o-mini'},
                None,
                id='headerless-profile-stays-headerless',
            ),
            pytest.param(
                {'model': 'openai/gpt-4o', 'base_url': _GW_A, 'extra_headers': _P},
                {'model': 'openai/gpt-4o', 'base_url': _GW_B},
                _O,
                id='base-url-change-drops',
            ),
            pytest.param(
                {'model': 'openai/gpt-4o', 'extra_headers': _P},
                {'model': 'anthropic/claude-sonnet-4'},
                _O,
                id='provider-change-drops',
            ),
            pytest.param(
                {
                    'model': 'openai/gpt-4o',
                    'provider_connection_id': 'A',
                    'extra_headers': _P,
                },
                {'model': 'openai/gpt-4o', 'provider_connection_id': 'B'},
                _O,
                id='connection-change-drops',
            ),
            pytest.param(
                {
                    'model': 'openai/gpt-4o',
                    'provider_connection_id': 'A',
                    'extra_headers': _P,
                },
                {'model': 'openai/gpt-4o', 'base_url': _GW_A},
                _O,
                id='unlink-drops',
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_ui_edit_save(
        self, async_session_maker, patch_route_db, stored, defaults, expected
    ):
        org_id, user_id = patch_route_db, str(ADMIN_USER_ID)
        conn_a, conn_b = await _create_connections(async_session_maker, org_id, user_id)
        conns = {'A': conn_a, 'B': conn_b}

        def wire(llm):
            ref = llm.get('provider_connection_id')
            return {**llm, 'provider_connection_id': conns[ref]} if ref else llm

        # API-created target profile plus a bystander with its own headers.
        for name, body in (
            ('target', stored),
            ('other', {'model': 'openai/gpt-4o', 'extra_headers': _X}),
        ):
            await save_profile(
                org_id=org_id,
                name=name,
                request=SaveProfileRequest.model_validate({'llm': wire(body)}),
                user_id=user_id,
            )
        await _set_org_agent_settings(
            async_session_maker,
            org_id,
            {'llm': {**wire(defaults), 'extra_headers': _O}},
        )

        await save_profile(
            org_id=org_id,
            name='target',
            request=SaveProfileRequest.model_validate(_UI_EDIT_BODY),
            user_id=user_id,
        )

        profiles = _load_profiles(await _read_org(async_session_maker, org_id))
        saved = profiles.require('target')
        assert saved.model == defaults['model']
        assert saved.extra_headers == expected
        assert profiles.require('other').extra_headers == _X
        if saved.provider_connection_id:
            # Connection handling unchanged: no inline credentials under a link.
            assert saved.api_key is None and saved.base_url is None
        # Activation snapshots the profile (headers included) into the member,
        # which is what the conversation launch reads.
        await activate_profile(org_id=org_id, name='target', user_id=user_id)
        member = await _read_member(async_session_maker, org_id, ADMIN_USER_ID)
        assert member.agent_settings_diff['llm'].get('extra_headers') == expected

    @pytest.mark.parametrize(
        'edit_case',
        [
            'same-destination',
            'different-endpoint',
            'different-unqualified-model',
            'without-secrets',
            'explicit-replace',
            'explicit-clear',
        ],
    )
    @pytest.mark.asyncio
    async def test_hidden_fields_follow_save_contract(
        self, async_session_maker, patch_route_db, edit_case
    ):
        org_id, user_id = patch_route_db, str(ADMIN_USER_ID)
        profile_fields = {
            'extra_headers': _P,
            'litellm_extra_body': {'user': 'from-profile'},
            'capability_overrides': {'supports_vision': False},
            'auth_type': 'subscription',
            'subscription_vendor': 'openai',
        }
        default_fields = {
            'extra_headers': _O,
            'litellm_extra_body': {'user': 'from-defaults'},
            'capability_overrides': {'supports_vision': True},
            'auth_type': 'api_key',
            'subscription_vendor': None,
        }
        aws_placeholders = {
            'aws_access_key_id': 'fixture-not-an-access-key',
            'aws_secret_access_key': 'fixture-not-a-secret-key',
            'aws_session_token': 'fixture-not-a-session-token',
        }
        empty_credentials = dict.fromkeys(aws_placeholders)
        model = 'openai/gpt-4o'
        next_model = model
        if edit_case == 'different-unqualified-model':
            model, next_model = 'gpt-4o', 'claude-3'
        endpoint = {'aws_bedrock_runtime_endpoint': _GW_A}
        await save_profile(
            org_id=org_id,
            name='work',
            request=SaveProfileRequest(
                llm=StrictLLM(
                    model=model, **endpoint, **profile_fields, **aws_placeholders
                )
            ),
            user_id=user_id,
        )
        before = _load_profiles(await _read_org(async_session_maker, org_id))
        before_wire = before.require('work').model_dump(
            mode='json', context={'expose_secrets': True}
        )
        for field, placeholder in aws_placeholders.items():
            assert before_wire[field] == placeholder, f'{field} missing on seed'

        next_endpoint = _GW_B if edit_case == 'different-endpoint' else _GW_A
        visible_edit = {
            'model': next_model,
            'aws_bedrock_runtime_endpoint': next_endpoint,
            'temperature': 0.7,
        }
        await _set_org_agent_settings(
            async_session_maker, org_id, {'llm': {**visible_edit, **default_fields}}
        )
        body = dict(_UI_EDIT_BODY)
        expected_fields, expected_credentials = profile_fields, aws_placeholders
        if edit_case in {'different-endpoint', 'different-unqualified-model'}:
            expected_fields, expected_credentials = default_fields, empty_credentials
        elif edit_case == 'without-secrets':
            body['include_secrets'] = False
            expected_credentials = empty_credentials
        elif edit_case == 'explicit-replace':
            expected_fields = {
                **default_fields,
                'extra_headers': _X,
                'litellm_extra_body': {'user': 'explicit-replacement'},
                'capability_overrides': {'supports_vision': True},
            }
            expected_credentials = {
                field: f'{value}-replacement'
                for field, value in aws_placeholders.items()
            }
            body['llm'] = {**visible_edit, **expected_fields, **expected_credentials}
        elif edit_case == 'explicit-clear':
            expected_fields = {
                **default_fields,
                'extra_headers': None,
                'litellm_extra_body': {},
                'capability_overrides': {},
            }
            expected_credentials = empty_credentials
            body['llm'] = {**visible_edit, **expected_fields, **expected_credentials}

        await save_profile(
            org_id=org_id,
            name='work',
            request=SaveProfileRequest.model_validate(body),
            user_id=user_id,
        )

        stored = _load_profiles(await _read_org(async_session_maker, org_id))
        saved = stored.require('work')
        for field, value in {**visible_edit, **expected_fields}.items():
            assert getattr(saved, field) == value, field
        server_view = saved.model_dump(mode='json', context={'expose_secrets': True})
        browser_view = await get_profile(org_id=org_id, name='work', user_id=user_id)
        for field, value in expected_credentials.items():
            assert server_view[field] == value, f'{field} failed persistence check'
            if value is not None:
                assert browser_view.llm.get(field) != value, f'{field} is exposed'

    # (request body, stored headers afterwards). The stored profile holds _P
    # and the org defaults hold _O for every case.
    @pytest.mark.parametrize(
        'body,expected',
        [
            pytest.param({}, _O, id='snapshot-without-flag-is-historical'),
            pytest.param(
                {'llm': {'model': 'openai/gpt-4o', 'extra_headers': _X}},
                _X,
                id='explicit-replace',
            ),
            pytest.param(
                {
                    'llm': {'model': 'openai/gpt-4o', 'extra_headers': _X},
                    'preserve_existing_extra_headers': True,
                },
                _X,
                id='explicit-replace-ignores-flag',
            ),
            pytest.param(
                {
                    'llm': {'model': 'openai/gpt-4o', 'extra_headers': None},
                    'preserve_existing_extra_headers': True,
                },
                None,
                id='explicit-clear-ignores-flag',
            ),
            pytest.param(
                {
                    'llm': {'model': 'openai/gpt-4o'},
                    'preserve_existing_extra_headers': True,
                },
                None,
                id='explicit-llm-is-authoritative',
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_api_save_semantics(
        self, async_session_maker, patch_route_db, body, expected
    ):
        org_id, user_id = patch_route_db, str(ADMIN_USER_ID)
        await save_profile(
            org_id=org_id,
            name='work',
            request=SaveProfileRequest(
                llm=StrictLLM(model='openai/gpt-4o', extra_headers=_P)
            ),
            user_id=user_id,
        )
        await _set_org_agent_settings(
            async_session_maker,
            org_id,
            {'llm': {'model': 'openai/gpt-4o', 'extra_headers': _O}},
        )

        await save_profile(
            org_id=org_id,
            name='work',
            request=SaveProfileRequest.model_validate(body),
            user_id=user_id,
        )

        saved = _load_profiles(await _read_org(async_session_maker, org_id))
        assert saved.require('work').extra_headers == expected

    @pytest.mark.asyncio
    async def test_flag_on_new_profile_uses_snapshot(
        self, async_session_maker, patch_route_db
    ):
        org_id = patch_route_db
        await _set_org_agent_settings(
            async_session_maker,
            org_id,
            {'llm': {'model': 'openai/gpt-4o', 'extra_headers': _O}},
        )
        await save_profile(
            org_id=org_id,
            name='fresh',
            request=SaveProfileRequest.model_validate(_UI_EDIT_BODY),
            user_id=str(ADMIN_USER_ID),
        )
        saved = _load_profiles(await _read_org(async_session_maker, org_id))
        assert saved.require('fresh').extra_headers == _O


class TestActivateTransactionAtomicity:
    """Activate must commit the org marker and the member diff together."""

    @pytest.mark.asyncio
    async def test_writes_org_active_and_member_diff_together(
        self, async_session_maker, patch_route_db
    ):
        org_id = patch_route_db
        await save_profile(
            org_id=org_id,
            name='work',
            request=SaveProfileRequest(
                llm=StrictLLM(
                    model='anthropic/claude-3-5-sonnet',
                    base_url='https://api.anthropic.com/v1',
                    api_key='activate-key',
                )
            ),
            user_id=str(ADMIN_USER_ID),
        )

        await activate_profile(org_id=org_id, name='work', user_id=str(ADMIN_USER_ID))

        org = await _read_org(async_session_maker, org_id)
        assert org is not None
        assert _load_profiles(org).active == 'work'

        member = await _read_member(async_session_maker, org_id, ADMIN_USER_ID)
        assert member is not None
        assert (
            member.agent_settings_diff['llm']['model'] == 'anthropic/claude-3-5-sonnet'
        )

    @pytest.mark.asyncio
    async def test_member_lookup_failure_rolls_back_org_active(
        self, async_session_maker, patch_route_db
    ):
        """If the member row vanishes between perm-check and the same-session
        member read, the helper must roll back the org-side update so we
        don't end up with the org marker advanced without the member diff
        applied.
        """
        org_id = patch_route_db
        await save_profile(
            org_id=org_id,
            name='work',
            request=SaveProfileRequest(llm=StrictLLM(model='openai/gpt-4o')),
            user_id=str(ADMIN_USER_ID),
        )
        # Sanity: no active profile yet.
        org_before = await _read_org(async_session_maker, org_id)
        assert _load_profiles(org_before).active is None

        # Drop the member row so the in-transaction lookup raises 404.
        async with async_session_maker() as session:
            result = await session.execute(
                select(OrgMember).where(OrgMember.org_id == org_id)
            )
            member = result.scalars().first()
            await session.delete(member)
            await session.commit()

        with pytest.raises(HTTPException) as exc:
            await activate_profile(
                org_id=org_id, name='work', user_id=str(ADMIN_USER_ID)
            )
        assert exc.value.status_code == 404

        org_after = await _read_org(async_session_maker, org_id)
        # No commit happened → org.active stays None.
        assert _load_profiles(org_after).active is None

    @pytest.mark.asyncio
    async def test_activate_masks_key_in_diff_and_persists_real_key_encrypted(
        self, async_session_maker, patch_route_db
    ):
        """A per-profile key must never be stored raw in the plain-JSON
        ``agent_settings_diff`` column, and it must actually take effect: the
        effective key resolves from the encrypted ``_llm_api_key`` column (via
        ``has_custom_llm_api_key``), not from the diff.
        """
        org_id = patch_route_db
        await save_profile(
            org_id=org_id,
            name='byor',
            request=SaveProfileRequest(
                llm=StrictLLM(
                    model='anthropic/claude-3-5-sonnet',
                    base_url='https://api.anthropic.com/v1',
                    api_key='byor-secret',
                )
            ),
            user_id=str(ADMIN_USER_ID),
        )

        await activate_profile(org_id=org_id, name='byor', user_id=str(ADMIN_USER_ID))

        member = await _read_member(async_session_maker, org_id, ADMIN_USER_ID)
        assert member is not None
        # The raw key never lands in the unencrypted diff column.
        assert member.agent_settings_diff['llm']['api_key'] == MASKED_API_KEY
        assert 'byor-secret' not in str(member.agent_settings_diff)
        # A non-managed (BYOR) key takes effect via the encrypted member store.
        assert member.has_custom_llm_api_key is True
        assert member.llm_api_key.get_secret_value() == 'byor-secret'


class TestActivateReplacesStaleCustomKey:
    """Activating a managed profile after a BYOR one must repopulate the shared
    _llm_api_key slot with a fresh managed key, not keep the stale dummy."""

    @pytest.mark.asyncio
    async def test_switching_to_managed_default_replaces_stale_custom_key(
        self, async_session_maker, patch_route_db
    ):
        org_id = patch_route_db

        await _set_org_agent_settings(
            async_session_maker,
            org_id,
            {'llm': {'model': 'openhands/deepseek-v4-flash', 'base_url': None}},
        )
        async with async_session_maker() as session:
            session.add(
                StoredVerifiedModel(
                    model_name='deepseek-v4-flash',
                    provider='openhands',
                    is_enabled=True,
                    is_verified=True,
                    is_free=True,
                    is_default=True,
                )
            )
            await session.commit()

        # 1. Activate a BYOR profile with a dummy key.
        await save_profile(
            org_id=org_id,
            name='TestModel',
            request=SaveProfileRequest(
                llm=StrictLLM(
                    model='anthropic/claude-3-5-sonnet',
                    base_url='https://api.anthropic.com/v1',
                    api_key='dummy-broken-key',
                )
            ),
            user_id=str(ADMIN_USER_ID),
        )
        await activate_profile(
            org_id=org_id, name='TestModel', user_id=str(ADMIN_USER_ID)
        )
        member = await _read_member(async_session_maker, org_id, ADMIN_USER_ID)
        assert member.has_custom_llm_api_key is True
        assert member.llm_api_key.get_secret_value() == 'dummy-broken-key'

        # 2. Switch back to managed Default. LiteLLM lookups are
        #    inconclusive-aware (verify_existing_key/verify_key return True on
        #    no-key / non-auth-failure), so mock both True — the force-rotate
        #    path must still replace the "valid"-looking dummy.
        with (
            patch(
                'storage.lite_llm_manager.LiteLlmManager.verify_existing_key',
                new=AsyncMock(return_value=True),
            ),
            patch(
                'storage.lite_llm_manager.LiteLlmManager.verify_key',
                new=AsyncMock(return_value=True),
            ),
            patch(
                'storage.lite_llm_manager.LiteLlmManager.delete_key_by_alias',
                new=AsyncMock(),
            ),
            patch(
                'storage.lite_llm_manager.LiteLlmManager.generate_key',
                new=AsyncMock(return_value='fresh-managed-key'),
            ),
        ):
            await activate_profile(
                org_id=org_id, name='Default', user_id=str(ADMIN_USER_ID)
            )

        member = await _read_member(async_session_maker, org_id, ADMIN_USER_ID)
        assert member.has_custom_llm_api_key is False
        assert member.llm_api_key.get_secret_value() == 'fresh-managed-key'
        assert member.llm_api_key.get_secret_value() != 'dummy-broken-key'
        org = await _read_org(async_session_maker, org_id)
        effective = SaasSettingsStore._get_effective_llm_api_key(org, member)
        assert effective is not None
        assert effective.get_secret_value() == 'fresh-managed-key'


class TestE2EStaleDefault401Repro:
    """E2E: after BYOR->managed switch-back, the launch-time effective key is
    not the stale dummy."""

    @pytest.mark.asyncio
    async def test_stale_dummy_not_effective_after_switch_back(
        self, async_session_maker, patch_route_db
    ):
        from unittest.mock import AsyncMock

        org_id = patch_route_db
        user_id = str(ADMIN_USER_ID)

        await _set_org_agent_settings(
            async_session_maker,
            org_id,
            {'llm': {'model': 'openhands/deepseek-v4-flash', 'base_url': None}},
        )
        async with async_session_maker() as session:
            session.add(
                StoredVerifiedModel(
                    model_name='deepseek-v4-flash',
                    provider='openhands',
                    is_enabled=True,
                    is_verified=True,
                    is_free=True,
                    is_default=True,
                )
            )
            await session.commit()

        with patch.multiple(
            'storage.lite_llm_manager.LiteLlmManager',
            verify_existing_key=AsyncMock(return_value=True),
            verify_key=AsyncMock(return_value=True),
            delete_key_by_alias=AsyncMock(),
            generate_key=AsyncMock(return_value='fresh-managed-key'),
        ):
            # 1. Activate BYOR TestModel with a dummy key.
            await save_profile(
                org_id=org_id,
                name='TestModel',
                request=SaveProfileRequest(
                    llm=StrictLLM(
                        model='anthropic/claude-3-5-sonnet',
                        base_url='https://api.anthropic.com/v1',
                        api_key='dummy-broken-key',
                    )
                ),
                user_id=user_id,
            )
            await activate_profile(org_id=org_id, name='TestModel', user_id=user_id)
            member = await _read_member(async_session_maker, org_id, ADMIN_USER_ID)
            assert member.llm_api_key.get_secret_value() == 'dummy-broken-key'

            # 2. Switch back to the managed Default.
            await activate_profile(org_id=org_id, name='Default', user_id=user_id)
            member = await _read_member(async_session_maker, org_id, ADMIN_USER_ID)

            # 3. Resolve the effective key the way load() does at launch.
            org = await _read_org(async_session_maker, org_id)
            effective = SaasSettingsStore._get_effective_llm_api_key(org, member)
            assert effective is not None
            eff_raw = (
                effective.get_secret_value()
                if hasattr(effective, 'get_secret_value')
                else effective
            )
            assert eff_raw != 'dummy-broken-key', (
                'stale dummy key still effective at conversation launch!'
            )
            assert eff_raw == 'fresh-managed-key'


class TestSwitchBackWithStaleOrgDefault:
    """Rotation must fire even when the org default agent_settings.llm is still
    pinned to the stale BYOR profile (classification comes from the activated
    profile's LLM, not the org default)."""

    @pytest.mark.asyncio
    async def test_switch_back_rotates_when_org_default_is_stale_byor(
        self, async_session_maker, patch_route_db
    ):
        org_id = patch_route_db
        user_id = str(ADMIN_USER_ID)

        async with async_session_maker() as session:
            session.add(
                StoredVerifiedModel(
                    model_name='deepseek-v4-flash',
                    provider='openhands',
                    is_enabled=True,
                    is_verified=True,
                    is_free=True,
                    is_default=True,
                )
            )
            await session.commit()

        with patch.multiple(
            'storage.lite_llm_manager.LiteLlmManager',
            verify_existing_key=AsyncMock(return_value=True),
            verify_key=AsyncMock(return_value=True),
            delete_key_by_alias=AsyncMock(),
            generate_key=AsyncMock(return_value='fresh-managed-key'),
        ):
            # 1. Activate a BYOR TestModel with a dummy key.
            await save_profile(
                org_id=org_id,
                name='TestModel',
                request=SaveProfileRequest(
                    llm=StrictLLM(
                        model='dummymodel',
                        base_url='dummymodel',
                        api_key='dummy-broken-key',
                    )
                ),
                user_id=user_id,
            )
            await activate_profile(org_id=org_id, name='TestModel', user_id=user_id)
            member = await _read_member(async_session_maker, org_id, ADMIN_USER_ID)
            assert member.has_custom_llm_api_key is True
            assert member.llm_api_key.get_secret_value() == 'dummy-broken-key'

            # 2. Mirror prod: org default agent_settings.llm stays pinned to
            #    the stale BYOR profile (profile switches don't rewrite it).
            await _set_org_agent_settings(
                async_session_maker,
                org_id,
                {'llm': {'model': 'dummymodel', 'base_url': 'dummymodel'}},
            )

            # 3. Switch back to managed Default.
            await activate_profile(org_id=org_id, name='Default', user_id=user_id)

        member = await _read_member(async_session_maker, org_id, ADMIN_USER_ID)
        assert member.has_custom_llm_api_key is False
        assert member.llm_api_key.get_secret_value() == 'fresh-managed-key'
        assert member.llm_api_key.get_secret_value() != 'dummy-broken-key'
        org = await _read_org(async_session_maker, org_id)
        effective = SaasSettingsStore._get_effective_llm_api_key(org, member)
        assert effective is not None
        assert effective.get_secret_value() == 'fresh-managed-key'


class TestSwitchBackManagedProfileWithNonDefaultProxyUrl:
    """A managed profile whose base_url is an all-hands.dev proxy URL that
    isn't byte-identical to LITE_LLM_API_URL is still recognized as managed and
    gets its stale key rotated (canonical detector)."""

    @pytest.mark.asyncio
    async def test_managed_profile_with_non_default_proxy_url_rotates_stale_key(
        self, async_session_maker, patch_route_db
    ):
        org_id = patch_route_db
        user_id = str(ADMIN_USER_ID)

        async with async_session_maker() as session:
            session.add(
                StoredVerifiedModel(
                    model_name='deepseek-v4-flash',
                    provider='openhands',
                    is_enabled=True,
                    is_verified=True,
                    is_free=True,
                    is_default=True,
                )
            )
            await session.commit()

        with patch.multiple(
            'storage.lite_llm_manager.LiteLlmManager',
            verify_existing_key=AsyncMock(return_value=True),
            verify_key=AsyncMock(return_value=True),
            delete_key_by_alias=AsyncMock(),
            generate_key=AsyncMock(return_value='fresh-managed-key'),
        ):
            # 1. Activate a BYOR profile with a dummy key.
            await save_profile(
                org_id=org_id,
                name='TestModel',
                request=SaveProfileRequest(
                    llm=StrictLLM(
                        model='dummymodel',
                        base_url='dummymodel',
                        api_key='dummy-broken-key',
                    )
                ),
                user_id=user_id,
            )
            await activate_profile(org_id=org_id, name='TestModel', user_id=user_id)
            member = await _read_member(async_session_maker, org_id, ADMIN_USER_ID)
            assert member.has_custom_llm_api_key is True
            assert member.llm_api_key.get_secret_value() == 'dummy-broken-key'

            # 2. Org default stays pinned to the stale BYOR profile.
            await _set_org_agent_settings(
                async_session_maker,
                org_id,
                {'llm': {'model': 'dummymodel', 'base_url': 'dummymodel'}},
            )

            # 3. Save + activate a keyless managed profile whose base_url is an
            #    all-hands.dev proxy URL not byte-identical to LITE_LLM_API_URL.
            await save_profile(
                org_id=org_id,
                name='StagingManaged',
                request=SaveProfileRequest(
                    llm=StrictLLM(
                        model='openhands/deepseek-v4-flash',
                        base_url='https://llm-proxy.staging.all-hands.dev',
                    )
                ),
                user_id=user_id,
            )
            await activate_profile(
                org_id=org_id, name='StagingManaged', user_id=user_id
            )

        member = await _read_member(async_session_maker, org_id, ADMIN_USER_ID)
        assert member.has_custom_llm_api_key is False
        assert member.llm_api_key.get_secret_value() == 'fresh-managed-key'
        assert member.llm_api_key.get_secret_value() != 'dummy-broken-key'
        org = await _read_org(async_session_maker, org_id)
        effective = SaasSettingsStore._get_effective_llm_api_key(org, member)
        assert effective is not None
        assert effective.get_secret_value() == 'fresh-managed-key'


class TestSwitchBackClearsStaleOrgLevelKey:
    """A stale org-level _llm_api_key (set when a BYOR profile was the org
    default) shadows the rotated member key at launch, so switch-back to a
    managed profile must clear it."""

    @pytest.mark.asyncio
    async def test_switch_back_clears_stale_org_llm_api_key(
        self, async_session_maker, patch_route_db
    ):
        org_id = patch_route_db
        user_id = str(ADMIN_USER_ID)

        async with async_session_maker() as session:
            session.add(
                StoredVerifiedModel(
                    model_name='deepseek-v4-flash',
                    provider='openhands',
                    is_enabled=True,
                    is_verified=True,
                    is_free=True,
                    is_default=True,
                )
            )
            await session.commit()

        with patch.multiple(
            'storage.lite_llm_manager.LiteLlmManager',
            verify_existing_key=AsyncMock(return_value=True),
            verify_key=AsyncMock(return_value=True),
            delete_key_by_alias=AsyncMock(),
            generate_key=AsyncMock(return_value='fresh-managed-key'),
        ):
            # 1. Activate a BYOR TestModel with a dummy key.
            await save_profile(
                org_id=org_id,
                name='TestModel',
                request=SaveProfileRequest(
                    llm=StrictLLM(
                        model='dummymodel',
                        base_url='dummymodel',
                        api_key='dummymodel',
                    )
                ),
                user_id=user_id,
            )
            await activate_profile(org_id=org_id, name='TestModel', user_id=user_id)

            # 2. Mirror prod: BYOR default saved via the org-defaults path, so
            #    both agent_settings.llm and the org-level _llm_api_key hold the
            #    dummy. The member slot is rotated by activate, but the org-level
            #    key persists until switch-back repairs it.
            await _set_org_agent_settings(
                async_session_maker,
                org_id,
                {'llm': {'model': 'dummymodel', 'base_url': 'dummymodel'}},
            )
            async with async_session_maker() as session:
                org = (
                    await session.execute(select(Org).where(Org.id == org_id))
                ).scalar_one()
                org.llm_api_key = 'dummymodel'
                await session.commit()

            org = await _read_org(async_session_maker, org_id)
            assert org.llm_api_key is not None
            assert org.llm_api_key.get_secret_value() == 'dummymodel'

            # 3. Switch back to managed Default.
            await activate_profile(org_id=org_id, name='Default', user_id=user_id)

        org = await _read_org(async_session_maker, org_id)
        assert org.llm_api_key is None, (
            'stale org-level BYOR key survived the switch-back — it would '
            'shadow the member managed key at launch (#421)'
        )
        member = await _read_member(async_session_maker, org_id, ADMIN_USER_ID)
        assert member.has_custom_llm_api_key is False
        assert member.llm_api_key.get_secret_value() == 'fresh-managed-key'
        effective = SaasSettingsStore._get_effective_llm_api_key(org, member)
        assert effective is not None
        assert effective.get_secret_value() == 'fresh-managed-key'
        assert effective.get_secret_value() != 'dummymodel'


class TestActivateLinkedProviderConnectionIsByok:
    """A profile linked to a provider connection is BYOR by construction: the
    connection always carries a real, user-supplied key. The managed-key
    classifier (which keys off ``base_url == LITE_LLM_API_URL``) must not run on
    a connection-resolved config — otherwise the connection's key is silently
    swapped for a deployment-managed key on SaaS while the raw key is sent to a
    proxy on self-hosted (#559)."""

    @pytest.mark.asyncio
    async def test_linked_profile_uses_connection_key_not_managed(
        self, async_session_maker, patch_route_db
    ):
        from server.constants import LITE_LLM_API_URL
        from server.routes.org_provider_connections import (
            ProviderConnectionCreateRequest,
            create_provider_connection,
        )

        org_id = patch_route_db
        user_id = str(ADMIN_USER_ID)

        async def _fake_get_org(org_id, user_id):  # noqa: ARG001
            async with async_session_maker() as session:
                result = await session.execute(select(Org).where(Org.id == org_id))
                return result.scalars().first()

        # ``patch_route_db`` wires the profiles router; also point the
        # provider-connections router's session + org lookup at the test db so
        # ``create_provider_connection`` persists against the same org row.
        with (
            patch(
                'server.routes.org_provider_connections.a_session_maker',
                async_session_maker,
            ),
            patch(
                'server.routes.org_provider_connections.OrgService.get_org_by_id',
                side_effect=_fake_get_org,
            ),
        ):
            # A connection whose base_url is the managed proxy URL. With the
            # bug, activating a linked profile classified this as "managed" and
            # ignored the connection's real key in favor of a deployment-managed
            # key.
            created = await create_provider_connection(
                org_id=org_id,
                request=ProviderConnectionCreateRequest(
                    display_name='Shared proxy',
                    api_key='sk-connection-real-key',
                    base_url=LITE_LLM_API_URL,
                ),
                user_id=user_id,
            )

            await save_profile(
                org_id=org_id,
                name='linked',
                request=SaveProfileRequest(
                    llm=StrictLLM(
                        model='anthropic/claude-3-5-sonnet',
                        provider_connection_id=created.id,
                    ),
                ),
                user_id=user_id,
            )

            await activate_profile(org_id=org_id, name='linked', user_id=user_id)

        member = await _read_member(async_session_maker, org_id, ADMIN_USER_ID)
        assert member.has_custom_llm_api_key is True, (
            'a linked provider connection is BYOR — its key must be used, not a '
            'managed key (#559)'
        )
        assert member.llm_api_key.get_secret_value() == 'sk-connection-real-key'

        org = await _read_org(async_session_maker, org_id)
        effective = SaasSettingsStore._get_effective_llm_api_key(org, member)
        assert effective is not None
        assert effective.get_secret_value() == 'sk-connection-real-key'


MEMBER_USER_ID = uuid.UUID('5594c7b6-f959-4b81-92e9-b09c206f5083')


class TestOrgDefaultsLinkedConnectionReachesMembers:
    """An org-defaults save of a profile linked to a provider connection must
    give every member the connection's key and base_url at launch, not only the
    admin who activated it: ``SaasSettingsStore.load`` resolves the link."""

    @pytest.mark.asyncio
    async def test_other_member_gets_connection_key_and_base_url(
        self, async_session_maker, patch_route_db
    ):
        from server.routes.org_models import OrgUpdate
        from server.routes.org_provider_connections import (
            ProviderConnectionCreateRequest,
            create_provider_connection,
        )
        from storage.org_store import OrgStore

        org_id = patch_route_db
        user_id = str(ADMIN_USER_ID)

        async with async_session_maker() as session:
            session.add(
                User(
                    id=MEMBER_USER_ID,
                    current_org_id=org_id,
                    user_consents_to_analytics=True,
                )
            )
            session.add(
                OrgMember(
                    org_id=org_id,
                    user_id=MEMBER_USER_ID,
                    role_id=10,
                    llm_api_key='member-managed-key',
                    agent_settings_diff={},
                    conversation_settings_diff={},
                    status='active',
                )
            )
            await session.commit()

        async def _fake_get_org(org_id, user_id):  # noqa: ARG001
            async with async_session_maker() as session:
                result = await session.execute(select(Org).where(Org.id == org_id))
                return result.scalars().first()

        with (
            patch('storage.org_store.a_session_maker', async_session_maker),
            patch('storage.user_store.a_session_maker', async_session_maker),
            patch('storage.saas_settings_store.a_session_maker', async_session_maker),
            patch(
                'server.routes.org_provider_connections.a_session_maker',
                async_session_maker,
            ),
            patch(
                'server.routes.org_provider_connections.OrgService.get_org_by_id',
                side_effect=_fake_get_org,
            ),
        ):
            created = await create_provider_connection(
                org_id=org_id,
                request=ProviderConnectionCreateRequest(
                    display_name='Azure',
                    api_key='sk-connection-key',
                    base_url='https://acme.openai.azure.com',
                ),
                user_id=user_id,
            )

            # The three requests the org-defaults Save button sends for a
            # linked profile: PATCH org settings, save profile, activate.
            await OrgStore.update_org(
                org_id=org_id,
                update_data=OrgUpdate(
                    agent_settings_diff={
                        'llm': {
                            'model': 'azure/gpt-4o',
                            'base_url': None,
                            'provider_connection_id': created.id,
                        }
                    }
                ),
                user_id=user_id,
            )
            await save_profile(
                org_id=org_id,
                name='linked',
                request=SaveProfileRequest(
                    llm=StrictLLM(
                        model='azure/gpt-4o', provider_connection_id=created.id
                    ),
                ),
                user_id=user_id,
            )
            await activate_profile(org_id=org_id, name='linked', user_id=user_id)

            # Load settings the way a conversation start does.
            member = await SaasSettingsStore(str(MEMBER_USER_ID)).load(
                resolve_agent_profile=True
            )

        llm = member.agent_settings.llm
        api_key = llm.api_key.get_secret_value() if llm.api_key else None
        assert (llm.model, llm.base_url, api_key) == (
            'azure/gpt-4o',
            'https://acme.openai.azure.com',
            'sk-connection-key',
        )

    @pytest.mark.asyncio
    async def test_member_gets_no_key_when_the_connection_is_gone(
        self, async_session_maker, patch_route_db
    ):
        """A linked org default whose connection row is gone must not send the
        member's key to the provider's default host; settings still load."""
        from server.routes.org_models import OrgUpdate
        from server.routes.org_provider_connections import (
            ProviderConnectionCreateRequest,
            create_provider_connection,
        )
        from storage.org_store import OrgStore

        org_id = patch_route_db
        async with async_session_maker() as session:
            session.add(
                User(
                    id=MEMBER_USER_ID,
                    current_org_id=org_id,
                    user_consents_to_analytics=True,
                )
            )
            session.add(
                OrgMember(
                    org_id=org_id,
                    user_id=MEMBER_USER_ID,
                    role_id=10,
                    llm_api_key='member-own-key',
                    has_custom_llm_api_key=True,
                    agent_settings_diff={},
                    conversation_settings_diff={},
                    status='active',
                )
            )
            await session.commit()

        async def _fake_get_org(org_id, user_id):  # noqa: ARG001
            async with async_session_maker() as session:
                result = await session.execute(select(Org).where(Org.id == org_id))
                return result.scalars().first()

        with (
            patch('storage.org_store.a_session_maker', async_session_maker),
            patch('storage.user_store.a_session_maker', async_session_maker),
            patch('storage.saas_settings_store.a_session_maker', async_session_maker),
            patch(
                'server.routes.org_provider_connections.a_session_maker',
                async_session_maker,
            ),
            patch(
                'server.routes.org_provider_connections.OrgService.get_org_by_id',
                side_effect=_fake_get_org,
            ),
        ):
            # Link the org default to a real connection: the org-defaults write
            # refuses a link to a connection that does not exist.
            created = await create_provider_connection(
                org_id=org_id,
                request=ProviderConnectionCreateRequest(
                    display_name='Azure', api_key='sk-connection-key'
                ),
                user_id=str(ADMIN_USER_ID),
            )
            await OrgStore.update_org(
                org_id=org_id,
                update_data=OrgUpdate(
                    agent_settings_diff={
                        'llm': {
                            'model': 'azure/gpt-4o',
                            'base_url': None,
                            'provider_connection_id': created.id,
                        }
                    }
                ),
                user_id=str(ADMIN_USER_ID),
            )

            # The delete route blocks a referenced connection (409), so a
            # dangling id comes from a row that is gone or failed validation:
            # drop the connection at the storage boundary.
            async with async_session_maker() as session:
                org = await session.get(Org, org_id)
                org.provider_connections = {'connections': {}}
                await session.commit()

            member = await SaasSettingsStore(str(MEMBER_USER_ID)).load()

        llm = member.agent_settings.llm
        assert llm.model == 'azure/gpt-4o'
        assert llm.api_key is None


class TestSaveLinkedProfileStripsInlineCredentials:
    """Linking a profile must not leave a stale inline key or base_url stored
    underneath the link: it would resurface silently on unlink and misreport
    ``api_key_set``."""

    @pytest.mark.asyncio
    async def test_link_clears_inline_key_and_base_url(
        self, async_session_maker, patch_route_db
    ):
        from server.routes.org_provider_connections import (
            ProviderConnectionCreateRequest,
            create_provider_connection,
        )

        org_id = patch_route_db
        user_id = str(ADMIN_USER_ID)

        async def _fake_get_org(org_id, user_id):  # noqa: ARG001
            async with async_session_maker() as session:
                result = await session.execute(select(Org).where(Org.id == org_id))
                return result.scalars().first()

        with (
            patch(
                'server.routes.org_provider_connections.a_session_maker',
                async_session_maker,
            ),
            patch(
                'server.routes.org_provider_connections.OrgService.get_org_by_id',
                side_effect=_fake_get_org,
            ),
        ):
            created = await create_provider_connection(
                org_id=org_id,
                request=ProviderConnectionCreateRequest(
                    display_name='Shared',
                    api_key='sk-connection-key',
                    base_url='https://shared.example.com',
                ),
                user_id=user_id,
            )

        # An unlinked profile with its own key and URL ...
        await save_profile(
            org_id=org_id,
            name='p',
            request=SaveProfileRequest(
                llm=StrictLLM(
                    model='anthropic/claude-3-5-sonnet',
                    api_key='sk-old-inline',
                    base_url='https://old.example.com',
                ),
            ),
            user_id=user_id,
        )
        # ... is then linked without typing a new key (the UI sends
        # ``preserve_existing_api_key`` in that case).
        await save_profile(
            org_id=org_id,
            name='p',
            request=SaveProfileRequest(
                llm=StrictLLM(
                    model='anthropic/claude-3-5-sonnet',
                    provider_connection_id=created.id,
                ),
                preserve_existing_api_key=True,
            ),
            user_id=user_id,
        )

        org = await _read_org(async_session_maker, org_id)
        stored = org.llm_profiles['profiles']['p']
        assert stored.get('api_key') is None
        assert stored.get('base_url') is None
        assert stored['provider_connection_id'] == created.id

        listed = await list_profiles(org_id=org_id, user_id=user_id)
        summary = next(p for p in listed.profiles if p.name == 'p')
        assert summary.api_key_set is False
