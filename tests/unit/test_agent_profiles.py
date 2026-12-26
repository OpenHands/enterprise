"""Unit + integration tests for the cloud Agent Profiles surface (#15044).

Covers the ``AgentProfiles`` container (SDK ``AgentProfileStoreProtocol``
conformance), the flat ``/api/agent-profiles`` router, the LLM-profile FK guard
wired into ``org_profiles``, and ``SaasSettingsStore._resolve_active_agent_profile``.
Mirrors the harness in ``test_org_profiles.py``: handlers are called directly
(``Depends`` resolved as kwargs) against a real Org row.
"""

import uuid
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException, status
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from openhands.app_server.app_conversation.live_status_app_conversation_service import (
    _apply_profile_secret_scope,
)
from openhands.app_server.sandbox.preset_sandbox_spec_service import (
    PresetSandboxSpecService,
)
from openhands.app_server.sandbox.sandbox_spec_models import SandboxSpecInfo
from openhands.app_server.settings.agent_profiles import (
    MAX_AGENT_PROFILES,
    AgentProfiles,
)
from openhands.app_server.settings.llm_profiles import LLMProfiles
from openhands.app_server.settings.settings_models import (
    SandboxGroupingStrategy,
    Settings,
)
from openhands.app_server.user.user_models import UserInfo
from openhands.app_server.user_auth import get_user_id
from openhands.sdk.llm import LLM
from openhands.sdk.mcp.config import MCPServer
from openhands.sdk.profiles import (
    SEED_PROFILE_NAME,
    ACPAgentProfile,
    AgentProfileStoreProtocol,
    OpenHandsAgentProfile,
    cascade_rename,
    find_referrers,
    save_profile_preserving_identity,
)
from server.verified_models.verified_model_service import StoredVerifiedModel
from storage.org import Org
from storage.org_mcp_servers import OrgMcpServer, dump_org_mcp_servers
from storage.org_member import OrgMember
from storage.role import Role
from storage.user import User

# Mock the database module before importing the routers so module-level imports
# don't touch a real engine (matches test_org_profiles.py).
with patch('storage.database.a_session_maker'):
    from server.routes.agent_profiles import (
        ActivateAgentProfileResponse,
        AgentProfileListResponse,
        RenameAgentProfileRequest,
        activate_agent_profile,
        clear_org_default_agent_profile,
        delete_agent_profile,
        get_agent_profile,
        get_agent_profile_launch_options,
        list_agent_profiles,
        materialize_agent_profile,
        rename_agent_profile,
        save_agent_profile,
        set_org_default_agent_profile,
    )
    from server.routes.agent_profiles import router as agent_profiles_router
    from server.routes.org_profiles import (
        RenameProfileRequest,
        delete_profile,
        rename_profile,
    )
    from storage.agent_profile_resolution import (
        load_agent_profiles,
        member_mcp_config,
    )

ORG_ID = uuid.UUID('6694c7b6-f959-4b81-92e9-b09c206f5081')
USER_ID = uuid.UUID('6694c7b6-f959-4b81-92e9-b09c206f5082')


# ── Container model ────────────────────────────────────────────────────────


class TestAgentProfilesContainer:
    def test_conforms_to_sdk_protocol(self):
        assert isinstance(AgentProfiles(), AgentProfileStoreProtocol)
        assert MAX_AGENT_PROFILES == 50

    def test_id_lifecycle_and_name_keyed_protocol_ops(self):
        store = AgentProfiles()
        created = save_profile_preserving_identity(
            store, OpenHandsAgentProfile(name='reviewer', llm_profile_ref='gpt')
        )
        assert created.revision == 0
        # overwrite keeps id, bumps revision; create mints a fresh id
        again = save_profile_preserving_identity(
            store, OpenHandsAgentProfile(name='reviewer', llm_profile_ref='haiku')
        )
        assert again.id == created.id and again.revision == 1
        assert store.load('reviewer').llm_profile_ref == 'haiku'
        assert store.name_for_id(created.id) == 'reviewer'

        save_profile_preserving_identity(
            store, ACPAgentProfile(name='claude', acp_server='claude-code')
        )
        summaries = {s['name']: s for s in store.list_summaries()}
        assert summaries['reviewer']['llm_profile_ref'] == 'haiku'
        assert summaries['claude']['llm_profile_ref'] is None  # ACP carries no ref

    def test_llm_profile_referrers_include_the_available_routes(self):
        """An LLM profile a profile only offers as a route is still referenced,
        so the FK guard keeps it from being deleted."""
        store = AgentProfiles()
        save_profile_preserving_identity(
            store,
            OpenHandsAgentProfile(
                name='reviewer',
                llm_profile_ref='primary',
                available_llm_profile_refs=['fallback'],
            ),
        )

        referrers = find_referrers(store, 'fallback')

        assert referrers == ['reviewer']

    @pytest.mark.parametrize(
        ('renamed', 'default_route', 'available_routes'),
        [
            ('primary', 'primary-v2', ['primary-v2', 'fallback']),
            ('fallback', 'primary', ['primary', 'fallback-v2']),
        ],
    )
    def test_llm_profile_rename_repoints_only_the_routes_that_cite_it(
        self, renamed, default_route, available_routes
    ):
        store = AgentProfiles()
        save_profile_preserving_identity(
            store,
            OpenHandsAgentProfile(
                name='reviewer',
                llm_profile_ref='primary',
                available_llm_profile_refs=['fallback'],
            ),
        )

        cascade_rename(store, renamed, f'{renamed}-v2')

        profile = store.load('reviewer')
        assert profile.llm_profile_ref == default_route
        assert profile.available_llm_profile_refs == available_routes

    def test_rename_preserves_id_and_active_pointer(self):
        store = AgentProfiles()
        p = save_profile_preserving_identity(
            store, OpenHandsAgentProfile(name='a', llm_profile_ref='gpt')
        )
        store.active = str(p.id)
        store.rename('a', 'b')
        assert store.name_for_id(p.id) == 'b'
        assert store.active == str(p.id)  # id-keyed pointer survives rename
        with pytest.raises(FileNotFoundError):
            store.load('a')

    def test_delete_clears_org_active_pointer(self):
        store = AgentProfiles()
        p = save_profile_preserving_identity(
            store, OpenHandsAgentProfile(name='a', llm_profile_ref='gpt')
        )
        store.active = str(p.id)
        store.delete('a')
        assert store.active is None

    def test_limit_enforced(self):
        store = AgentProfiles()
        for i in range(MAX_AGENT_PROFILES):
            save_profile_preserving_identity(
                store, OpenHandsAgentProfile(name=f'p{i}', llm_profile_ref='gpt')
            )
        from openhands.sdk.profiles import ProfileLimitExceeded

        with pytest.raises(ProfileLimitExceeded):
            save_profile_preserving_identity(
                store,
                OpenHandsAgentProfile(name='over', llm_profile_ref='gpt'),
                max_profiles=MAX_AGENT_PROFILES,
            )

    def test_encrypted_json_roundtrip_via_dict(self):
        store = AgentProfiles()
        save_profile_preserving_identity(
            store, OpenHandsAgentProfile(name='r', llm_profile_ref='gpt')
        )
        dumped = store.model_dump(mode='json', context={'expose_secrets': True})
        reloaded = AgentProfiles.model_validate(dumped)
        assert reloaded.load('r').llm_profile_ref == 'gpt'

    def test_invalid_entry_is_skipped_not_fatal(self):
        store = AgentProfiles.model_validate(
            {'profiles': {'bad': {'agent_kind': 'nonsense'}}, 'active': None}
        )
        assert store.list_summaries() == []

    @staticmethod
    def _with_unreadable(name: str) -> AgentProfiles:
        return AgentProfiles.model_validate(
            {
                'profiles': {
                    str(uuid.uuid4()): {
                        'name': name,
                        'agent_kind': 'openhands',
                        'schema_version': 99,
                    }
                }
            }
        )

    def test_save_rejects_the_name_of_an_unreadable_profile(self):
        store = self._with_unreadable('future')
        with pytest.raises(FileExistsError):
            save_profile_preserving_identity(
                store, OpenHandsAgentProfile(name='future', llm_profile_ref='gpt')
            )

    def test_rename_rejects_the_name_of_an_unreadable_profile(self):
        store = self._with_unreadable('future')
        save_profile_preserving_identity(
            store, OpenHandsAgentProfile(name='a', llm_profile_ref='gpt')
        )
        with pytest.raises(FileExistsError):
            store.rename('a', 'future')

    def test_limit_counts_unreadable_profiles(self):
        from openhands.sdk.profiles import ProfileLimitExceeded

        store = self._with_unreadable('future')
        for i in range(MAX_AGENT_PROFILES - 1):
            save_profile_preserving_identity(
                store, OpenHandsAgentProfile(name=f'p{i}', llm_profile_ref='gpt')
            )
        with pytest.raises(ProfileLimitExceeded):
            save_profile_preserving_identity(
                store,
                OpenHandsAgentProfile(name='over', llm_profile_ref='gpt'),
                max_profiles=MAX_AGENT_PROFILES,
            )


def test_load_agent_profiles_defaults_empty_and_degrades():
    org = MagicMock(spec=Org)
    org.id = ORG_ID
    org.agent_profiles = None
    assert load_agent_profiles(org).list_summaries() == []
    # Garbage envelope degrades to empty rather than raising.
    org.agent_profiles = {'profiles': 'not-a-dict'}
    assert load_agent_profiles(org).list_summaries() == []


def test_member_mcp_config_degrades_on_non_validation_error():
    """MCP compatibility failures beyond ValidationError degrade to {}, not raise."""
    member = MagicMock(spec=OrgMember)
    member.effective_mcp_config = {'mcpServers': {}}
    with patch(
        'storage.agent_profile_resolution.coerce_persisted_mcp_config',
        side_effect=TypeError('contract drift'),
    ):
        assert member_mcp_config(member) == {}


def test_member_mcp_config_migrates_legacy_wrapper_and_scalar_auth():
    member = MagicMock(spec=OrgMember)
    member.effective_mcp_config = {
        'mcpServers': {
            'shttp': {
                'url': 'https://example.com/mcp',
                'timeout': 60,
                'auth': 'legacy-token',
            }
        }
    }

    migrated = member_mcp_config(member)

    assert migrated['shttp'].url == 'https://example.com/mcp'
    assert migrated['shttp'].timeout == 60
    auth = migrated['shttp'].auth
    assert auth is not None
    assert auth.to_http_headers() == {'Authorization': 'Bearer legacy-token'}


# ── Router integration (real Org row) ──────────────────────────────────────


@pytest.fixture
def seeded_org(session_maker):
    with session_maker() as session:
        session.add(Role(id=20, name='member', rank=3))
        session.add(
            Org(
                id=ORG_ID,
                name='agent-profile-test-org',
                org_version=1,
                enable_proactive_conversation_starters=True,
                # An LLM profile the seed/resolve can reference.
                llm_profiles={
                    'profiles': {'Default': {'model': 'gpt-4o', 'api_key': 'k'}},
                    'active': 'Default',
                },
            )
        )
        session.add(
            User(id=USER_ID, current_org_id=ORG_ID, user_consents_to_analytics=True)
        )
        session.add(
            OrgMember(
                org_id=ORG_ID,
                user_id=USER_ID,
                role_id=20,
                llm_api_key='initial-key',
                agent_settings_diff={},
                conversation_settings_diff={},
                status='active',
            )
        )
        session.commit()
    return ORG_ID


@pytest.fixture
def patch_agent_routes(async_session_maker, seeded_org):
    async def _fake_get_org(org_id, user_id):  # noqa: ARG001
        async with async_session_maker() as session:
            result = await session.execute(select(Org).where(Org.id == org_id))
            return result.scalars().first()

    with (
        patch('server.routes.agent_profiles.a_session_maker', async_session_maker),
        patch(
            'server.routes.agent_profiles.OrgService.get_org_by_id',
            side_effect=_fake_get_org,
        ),
    ):
        yield seeded_org


async def _read_member(async_session_maker, org_id, user_id):
    async with async_session_maker() as session:
        result = await session.execute(
            select(OrgMember).where(
                OrgMember.org_id == org_id, OrgMember.user_id == user_id
            )
        )
        return result.scalars().first()


def _profile_named(listing: AgentProfileListResponse, name: str):
    return next(profile for profile in listing.profiles if profile.name == name)


class TestAgentProfileRouterLifecycle:
    @pytest.mark.asyncio
    async def test_save_list_get_rename_activate_delete(
        self, async_session_maker, patch_agent_routes
    ):
        org_id = patch_agent_routes
        uid = str(USER_ID)

        # save (create)
        await save_agent_profile(
            name='reviewer',
            body={'llm_profile_ref': 'Default'},
            effective_org_id=org_id,
            user_id=uid,
        )
        # list shows it alongside the member's seeded personal default
        listing = await list_agent_profiles(effective_org_id=org_id, user_id=uid)
        assert [p.name for p in listing.profiles] == [SEED_PROFILE_NAME, 'reviewer']
        reviewer = _profile_named(listing, 'reviewer')
        profile_id = reviewer.id
        assert profile_id is not None
        assert reviewer.llm_profile_ref == 'Default'

        # get detail (profile is the typed discriminated union, not a dict)
        detail = await get_agent_profile(
            name='reviewer', effective_org_id=org_id, user_id=uid
        )
        assert detail.profile.agent_kind == 'openhands'
        assert detail.profile.llm_profile_ref == 'Default'

        # overwrite bumps revision, keeps id
        await save_agent_profile(
            name='reviewer',
            body={'llm_profile_ref': 'Default', 'tool_concurrency_limit': 3},
            effective_org_id=org_id,
            user_id=uid,
        )
        listing = await list_agent_profiles(effective_org_id=org_id, user_id=uid)
        reviewer = _profile_named(listing, 'reviewer')
        assert reviewer.id == profile_id
        assert reviewer.revision == 1

        # rename preserves id
        await rename_agent_profile(
            name='reviewer',
            request=RenameAgentProfileRequest(new_name='lead-reviewer'),
            effective_org_id=org_id,
            user_id=uid,
        )
        listing = await list_agent_profiles(effective_org_id=org_id, user_id=uid)
        reviewer = _profile_named(listing, 'lead-reviewer')
        assert reviewer.id == profile_id

        # activate writes the per-member pointer (pointer-only)
        resp = await activate_agent_profile(
            profile_id=profile_id, effective_org_id=org_id, user_id=uid
        )
        assert isinstance(resp, ActivateAgentProfileResponse)
        assert resp.agent_settings_applied is False
        member = await _read_member(async_session_maker, org_id, USER_ID)
        assert member.active_agent_profile_id == profile_id

        # delete clears the pointer
        await delete_agent_profile(
            name='lead-reviewer', effective_org_id=org_id, user_id=uid
        )
        member = await _read_member(async_session_maker, org_id, USER_ID)
        assert member.active_agent_profile_id is None
        # Read the row directly (calling list here would lazily re-seed a default).
        async with async_session_maker() as session:
            org = (
                (await session.execute(select(Org).where(Org.id == org_id)))
                .scalars()
                .first()
            )
        assert load_agent_profiles(org).list_summaries() == []


class TestDeleteClearsAllMemberPointers:
    """Deleting a profile must clear every org member's pointer to it, not
    just the acting member's (activation is per-member)."""

    @pytest.mark.asyncio
    async def test_delete_clears_other_members_active_pointer(
        self, async_session_maker, patch_agent_routes
    ):
        org_id = patch_agent_routes
        uid = str(USER_ID)
        other_user_id = uuid.UUID('6694c7b6-f959-4b81-92e9-b09c206f5099')

        async with async_session_maker() as session:
            session.add(
                User(
                    id=other_user_id,
                    current_org_id=org_id,
                    user_consents_to_analytics=True,
                )
            )
            session.add(
                OrgMember(
                    org_id=org_id,
                    user_id=other_user_id,
                    role_id=20,
                    llm_api_key='other-initial-key',
                    agent_settings_diff={},
                    conversation_settings_diff={},
                    status='active',
                )
            )
            await session.commit()

        await save_agent_profile(
            name='shared',
            body={'llm_profile_ref': 'Default'},
            effective_org_id=org_id,
            user_id=uid,
        )
        listing = await list_agent_profiles(effective_org_id=org_id, user_id=uid)
        profile_id = _profile_named(listing, 'shared').id
        assert profile_id is not None

        # Both members activate the same profile independently.
        await activate_agent_profile(
            profile_id=profile_id, effective_org_id=org_id, user_id=uid
        )
        await activate_agent_profile(
            profile_id=profile_id, effective_org_id=org_id, user_id=str(other_user_id)
        )
        other_member = await _read_member(async_session_maker, org_id, other_user_id)
        assert other_member.active_agent_profile_id == profile_id

        # The acting member deletes the profile.
        await delete_agent_profile(name='shared', effective_org_id=org_id, user_id=uid)

        acting_member = await _read_member(async_session_maker, org_id, USER_ID)
        assert acting_member.active_agent_profile_id is None
        other_member = await _read_member(async_session_maker, org_id, other_user_id)
        assert other_member.active_agent_profile_id is None, (
            "other member's pointer must be cleared too"
        )


class TestAgentProfileRouterErrors:
    @pytest.mark.asyncio
    async def test_get_missing_404(self, patch_agent_routes):
        with pytest.raises(HTTPException) as exc:
            await get_agent_profile(
                name='nope', effective_org_id=patch_agent_routes, user_id=str(USER_ID)
            )
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_delete_missing_is_idempotent_200(self, patch_agent_routes):
        # A missing name resolves 200 (no raise), matching the ts-client
        # AgentProfilesClient contract and the local agent-server delete_profile.
        # Canvas's delete mutation has no 404 branch.
        resp = await delete_agent_profile(
            name='never-existed',
            effective_org_id=patch_agent_routes,
            user_id=str(USER_ID),
        )
        assert resp.name == 'never-existed'

    @pytest.mark.asyncio
    async def test_activate_unknown_id_404(self, patch_agent_routes):
        with pytest.raises(HTTPException) as exc:
            await activate_agent_profile(
                profile_id=str(uuid.uuid4()),
                effective_org_id=patch_agent_routes,
                user_id=str(USER_ID),
            )
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_save_invalid_payload_422(self, patch_agent_routes):
        with pytest.raises(HTTPException) as exc:
            # cross-variant mongrel: acp_kind payload carrying llm_profile_ref
            await save_agent_profile(
                name='bad',
                body={'agent_kind': 'acp', 'llm_profile_ref': 'x'},
                effective_org_id=patch_agent_routes,
                user_id=str(USER_ID),
            )
        assert exc.value.status_code == 422

    @pytest.mark.asyncio
    async def test_materialize_dangling_llm_ref_is_invalid_not_404(
        self, patch_agent_routes
    ):
        org_id = patch_agent_routes
        uid = str(USER_ID)
        await save_agent_profile(
            name='dangler',
            body={'llm_profile_ref': 'does-not-exist'},
            effective_org_id=org_id,
            user_id=uid,
        )
        diag = await materialize_agent_profile(
            name='dangler', effective_org_id=org_id, user_id=uid
        )
        assert diag.valid is False
        assert any('does-not-exist' in e for e in diag.errors)

    @pytest.mark.asyncio
    async def test_materialize_valid_profile(self, patch_agent_routes):
        org_id = patch_agent_routes
        uid = str(USER_ID)
        await save_agent_profile(
            name='ok',
            body={'llm_profile_ref': 'Default'},
            effective_org_id=org_id,
            user_id=uid,
        )
        diag = await materialize_agent_profile(
            name='ok', effective_org_id=org_id, user_id=uid
        )
        assert diag.valid is True
        assert diag.llm_profile_resolved is True

    async def test_materialize_resolves_live_deployment_default(
        self,
        async_session_maker,
        patch_agent_routes,
        monkeypatch,
    ):
        from server import constants

        monkeypatch.setattr(constants, 'DEPLOYMENT_MODE', 'self_hosted')
        monkeypatch.setattr(constants, 'OPENHANDS_LLM_PROVIDER_ROUTE', 'proxy')
        monkeypatch.setattr(constants, 'LITE_LLM_API_URL', 'http://litellm.test:4000')
        org_id, uid = patch_agent_routes, str(USER_ID)
        async with async_session_maker() as session:
            org = await session.get(Org, org_id)
            org.llm_profiles = {
                'profiles': {'Default': {'model': 'openhands/default'}},
                'active': 'Default',
            }
            await session.commit()
        await save_agent_profile(
            name='reviewer',
            body={'llm_profile_ref': 'Default'},
            effective_org_id=org_id,
            user_id=uid,
        )

        for route in ['first-route', 'second-route']:
            monkeypatch.setattr(
                constants, 'LITELLM_DEFAULT_MODEL', f'litellm_proxy/{route}'
            )
            diag = await materialize_agent_profile(
                name='reviewer', effective_org_id=org_id, user_id=uid
            )
            assert diag.valid is True
            assert diag.resolved_settings['llm']['model'] == f'openhands/{route}'
            assert (
                diag.resolved_settings['llm']['base_url'] == 'http://litellm.test:4000'
            )


class TestListAgentProfiles:
    @pytest.mark.asyncio
    async def test_empty_personal_store_seeds_default_profile(
        self, async_session_maker, patch_agent_routes
    ):
        """The first personal list seeds a default profile without activating it."""
        org_id = patch_agent_routes
        uid = str(USER_ID)

        listing = await list_agent_profiles(effective_org_id=org_id, user_id=uid)

        assert isinstance(listing, AgentProfileListResponse)
        assert [p.name for p in listing.profiles] == [SEED_PROFILE_NAME]
        seeded = listing.profiles[0]
        assert seeded.scope == 'personal'
        assert seeded.llm_profile_ref == 'Default'
        assert listing.active_agent_profile_id is None
        member = await _read_member(async_session_maker, org_id, USER_ID)
        assert member.active_agent_profile_id is None
        assert member.agent_profiles is not None

    @pytest.mark.asyncio
    async def test_listing_seed_preserves_composed_member_launch_settings(
        self, async_session_maker, patch_agent_routes
    ):
        org_id = patch_agent_routes
        uid = str(USER_ID)
        async with async_session_maker() as session:
            org = await session.get(Org, org_id)
            org.llm_profiles = {
                'profiles': {
                    'Default': {'model': 'gpt-4o', 'api_key': 'default-key'},
                    'team': {'model': 'openai/gpt-5', 'api_key': 'team-key'},
                },
                'active': 'team',
            }
            user = await session.get(User, USER_ID)
            user.enable_sound_notifications = True
            member = await session.get(OrgMember, (org_id, USER_ID))
            member.agent_settings_diff = {'llm': {'model': 'anthropic/claude-member'}}
            await session.commit()

        listing = await list_agent_profiles(effective_org_id=org_id, user_id=uid)

        assert listing.active_agent_profile_id is None
        seeded = _profile_named(listing, SEED_PROFILE_NAME)
        assert seeded.llm_profile_ref == 'team'

        from storage.saas_settings_store import SaasSettingsStore

        with _launch_store_patches(async_session_maker):
            settings = await SaasSettingsStore(uid, effective_org_id=org_id).load(
                resolve_agent_profile=True
            )

        assert settings is not None
        assert settings.active_agent_profile_id is None
        assert settings.agent_settings.llm.model == 'anthropic/claude-member'
        member = await _read_member(async_session_maker, org_id, USER_ID)
        assert member.active_agent_profile_id is None

    @pytest.mark.asyncio
    async def test_deleting_personal_default_reseeds_it(
        self, async_session_maker, patch_agent_routes
    ):
        org_id = patch_agent_routes
        uid = str(USER_ID)
        first = await list_agent_profiles(effective_org_id=org_id, user_id=uid)
        old_id = _profile_named(first, SEED_PROFILE_NAME).id

        await delete_agent_profile(
            name=SEED_PROFILE_NAME,
            scope='personal',
            effective_org_id=org_id,
            user_id=uid,
        )

        second = await list_agent_profiles(effective_org_id=org_id, user_id=uid)
        seeded = _profile_named(second, SEED_PROFILE_NAME)
        assert seeded.scope == 'personal'
        assert seeded.id != old_id
        assert second.active_agent_profile_id is None
        member = await _read_member(async_session_maker, org_id, USER_ID)
        assert member.active_agent_profile_id is None

    @pytest.mark.asyncio
    async def test_lists_saved_profiles_and_member_pointer(
        self, async_session_maker, patch_agent_routes
    ):
        org_id = patch_agent_routes
        uid = str(USER_ID)

        await save_agent_profile(
            name='reviewer',
            body={'llm_profile_ref': 'Default'},
            effective_org_id=org_id,
            user_id=uid,
        )
        listing = await list_agent_profiles(effective_org_id=org_id, user_id=uid)

        assert [p.name for p in listing.profiles] == [SEED_PROFILE_NAME, 'reviewer']
        seeded = _profile_named(listing, SEED_PROFILE_NAME)
        assert seeded.scope == 'personal'
        assert listing.active_agent_profile_id is None

    @pytest.mark.asyncio
    async def test_falls_back_to_org_wide_active_pointer(
        self, async_session_maker, patch_agent_routes
    ):
        """A member with no pointer of their own resolves to the org-wide
        default (set explicitly via activate, not by any implicit write)."""
        org_id = patch_agent_routes
        uid = str(USER_ID)

        store = AgentProfiles()
        profile = save_profile_preserving_identity(
            store, OpenHandsAgentProfile(name='default', llm_profile_ref='Default')
        )
        object.__setattr__(store, 'active', str(profile.id))
        await _set_agent_profiles(async_session_maker, org_id, store)

        listing = await list_agent_profiles(effective_org_id=org_id, user_id=uid)

        assert listing.active_agent_profile_id == str(profile.id)
        member = await _read_member(async_session_maker, org_id, USER_ID)
        assert member.active_agent_profile_id is None


# ── FK guard wired into the LLM-profile router ─────────────────────────────


@pytest.fixture
def patch_org_profile_routes(async_session_maker, seeded_org):
    async def _fake_get_org(org_id, user_id):  # noqa: ARG001
        async with async_session_maker() as session:
            result = await session.execute(select(Org).where(Org.id == org_id))
            return result.scalars().first()

    with (
        patch('server.routes.org_profiles.a_session_maker', async_session_maker),
        patch(
            'server.routes.org_profiles.OrgService.get_org_by_id',
            side_effect=_fake_get_org,
        ),
    ):
        yield seeded_org


async def _set_agent_profiles(async_session_maker, org_id, agent_profiles):
    async with async_session_maker() as session:
        org = (
            (await session.execute(select(Org).where(Org.id == org_id)))
            .scalars()
            .first()
        )
        org.agent_profiles = agent_profiles.model_dump(
            mode='json', context={'expose_secrets': True}
        )
        await session.commit()


async def _set_title_llm_profile(async_session_maker, org_id, name):
    async with async_session_maker() as session:
        await session.execute(
            update(OrgMember)
            .where(
                OrgMember.org_id == org_id,
                OrgMember.user_id == USER_ID,
            )
            .values(title_llm_profile=name)
        )
        await session.commit()


async def _set_llm_profiles(async_session_maker, org_id, names, active):
    """Replace the org's LLM profiles with copies of the seeded ``Default``."""
    async with async_session_maker() as session:
        org = (
            (await session.execute(select(Org).where(Org.id == org_id)))
            .scalars()
            .first()
        )
        llm = org.llm_profiles['profiles']['Default']
        org.llm_profiles = {
            'profiles': {name: llm for name in names},
            'active': active,
        }
        await session.commit()


async def _save_personal_profile(name, llm_profile_ref):
    await save_agent_profile(
        name=name,
        body={'llm_profile_ref': llm_profile_ref},
        scope='personal',
        effective_org_id=ORG_ID,
        user_id=str(USER_ID),
    )


async def _personal_llm_profile_ref(name):
    detail = await get_agent_profile(
        name=name, scope='personal', effective_org_id=ORG_ID, user_id=str(USER_ID)
    )
    return detail.profile.llm_profile_ref


class TestLLMProfileFKGuard:
    @pytest.mark.asyncio
    async def test_delete_clears_member_title_profile_pointer(
        self, async_session_maker, patch_org_profile_routes
    ):
        org_id = patch_org_profile_routes
        await _set_title_llm_profile(async_session_maker, org_id, 'Default')

        await delete_profile(org_id=org_id, name='Default', user_id=str(USER_ID))

        member = await _read_member(async_session_maker, org_id, USER_ID)
        assert member.title_llm_profile is None

    @pytest.mark.asyncio
    async def test_delete_blocked_by_referencing_agent_profile(
        self, async_session_maker, patch_org_profile_routes
    ):
        org_id = patch_org_profile_routes
        # Reference the org's 'Default' LLM profile from an agent profile.
        ap = AgentProfiles()
        save_profile_preserving_identity(
            ap, OpenHandsAgentProfile(name='reviewer', llm_profile_ref='Default')
        )
        await _set_agent_profiles(async_session_maker, org_id, ap)

        with pytest.raises(HTTPException) as exc:
            await delete_profile(org_id=org_id, name='Default', user_id=str(USER_ID))
        assert exc.value.status_code == 409
        assert 'reviewer' in str(exc.value.detail)

    @pytest.mark.asyncio
    async def test_delete_moves_personal_agent_profiles_to_default_llm_profile(
        self, async_session_maker, patch_org_profile_routes, patch_agent_routes
    ):
        # Arrange
        org_id = patch_org_profile_routes
        # A saved LLM profile name is not held to the agent profile name
        # pattern, so the default may contain a space.
        await _set_llm_profiles(
            async_session_maker, org_id, ['retired', 'Team default'], 'Team default'
        )
        await _save_personal_profile('mine', llm_profile_ref='retired')

        # Act
        await delete_profile(org_id=org_id, name='retired', user_id=str(USER_ID))

        # Assert
        assert await _personal_llm_profile_ref('mine') == 'Team default'

    @pytest.mark.asyncio
    async def test_delete_moves_personal_agent_profiles_to_live_default_llm_profile(
        self, async_session_maker, patch_org_profile_routes, patch_agent_routes
    ):
        # Arrange: no stored profile is left to be the default, but the
        # deployment serves a live ``Default``.
        org_id = patch_org_profile_routes
        await _set_llm_profiles(async_session_maker, org_id, ['retired'], 'retired')
        async with async_session_maker() as session:
            session.add(
                StoredVerifiedModel(
                    model_name='managed-default',
                    provider='openhands',
                    is_enabled=True,
                    is_verified=True,
                    is_free=True,
                    is_default=True,
                )
            )
            await session.commit()
        await _save_personal_profile('mine', llm_profile_ref='retired')

        # Act
        await delete_profile(org_id=org_id, name='retired', user_id=str(USER_ID))

        # Assert
        assert await _personal_llm_profile_ref('mine') == 'Default'

    @pytest.mark.asyncio
    async def test_delete_refused_when_personal_agent_profiles_have_no_default_left(
        self, patch_org_profile_routes, patch_agent_routes
    ):
        # Arrange: the seeded org's only LLM profile is its default.
        org_id = patch_org_profile_routes
        await _save_personal_profile('mine', llm_profile_ref='Default')

        # Act
        with pytest.raises(HTTPException) as exc:
            await delete_profile(org_id=org_id, name='Default', user_id=str(USER_ID))

        # Assert
        assert exc.value.status_code == 409
        assert 'Set another LLM profile as the default first' in exc.value.detail

    @pytest.mark.asyncio
    async def test_rename_cascades_to_agent_profile_ref(
        self, async_session_maker, patch_org_profile_routes
    ):
        org_id = patch_org_profile_routes
        ap = AgentProfiles()
        save_profile_preserving_identity(
            ap, OpenHandsAgentProfile(name='reviewer', llm_profile_ref='Default')
        )
        await _set_agent_profiles(async_session_maker, org_id, ap)
        await _set_title_llm_profile(async_session_maker, org_id, 'Default')

        await rename_profile(
            org_id=org_id,
            name='Default',
            request=RenameProfileRequest(new_name='Default-v2'),
            user_id=str(USER_ID),
        )

        async with async_session_maker() as session:
            org = (
                (await session.execute(select(Org).where(Org.id == org_id)))
                .scalars()
                .first()
            )
            reloaded = load_agent_profiles(org)
            assert reloaded.load('reviewer').llm_profile_ref == 'Default-v2'
            assert 'Default-v2' in (org.llm_profiles or {}).get('profiles', {})
        member = await _read_member(async_session_maker, org_id, USER_ID)
        assert member.title_llm_profile == 'Default-v2'


# ── SaasSettingsStore resolution + provenance ──────────────────────────────


class TestResolveActiveAgentProfile:
    def _store(self):
        with patch('storage.database.a_session_maker'):
            from storage.saas_settings_store import SaasSettingsStore
        return SaasSettingsStore(str(USER_ID))

    def _org_with(self, agent_profile):
        org = MagicMock(spec=Org)
        org.id = ORG_ID
        ap = AgentProfiles()
        save_profile_preserving_identity(ap, agent_profile)
        org.agent_profiles = ap.model_dump(
            mode='json', context={'expose_secrets': True}
        )
        org.llm_profiles = {
            'profiles': {'Default': {'model': 'gpt-4o', 'api_key': 'orgkey'}},
            'active': 'Default',
        }
        return org, next(iter(ap.profiles))

    def test_no_pointer_returns_none(self):
        store = self._store()
        org = MagicMock(spec=Org)
        org.id = ORG_ID
        org.agent_profiles = None
        member = MagicMock(spec=OrgMember)
        member.agent_profiles = None
        member.active_agent_profile_id = None
        assert store._resolve_active_agent_profile(org, member, {}, None) is None

    def test_falls_back_to_org_wide_active_pointer_when_member_pointer_unset(self):
        """A member with no per-member pointer of their own must still
        resolve to the org-wide default (``AgentProfiles.active``), if one
        happens to be set, rather than falling back to composed settings."""
        store = self._store()
        org, pid = self._org_with(
            OpenHandsAgentProfile(name='reviewer', llm_profile_ref='Default')
        )
        ap = AgentProfiles.model_validate(org.agent_profiles)
        ap.active = pid
        org.agent_profiles = ap.model_dump(
            mode='json', context={'expose_secrets': True}
        )

        member = MagicMock(spec=OrgMember)
        member.agent_profiles = None
        member.active_agent_profile_id = None

        result = store._resolve_active_agent_profile(org, member, {}, None)
        assert result is not None
        _dump, resolved_id, _revision, _refs, _sandbox, _grouping, _level = result
        assert resolved_id == pid

    def test_stale_pointer_rejects_the_launch(self):
        store = self._store()
        org = MagicMock(spec=Org)
        org.id = ORG_ID
        org.agent_profiles = None
        member = MagicMock(spec=OrgMember)
        member.agent_profiles = None
        member.active_agent_profile_id = str(uuid.uuid4())
        with pytest.raises(HTTPException) as exc:
            store._resolve_active_agent_profile(org, member, {}, None)
        assert exc.value.status_code == 404

    def test_resolves_openhands_profile_and_returns_provenance(self):
        store = self._store()
        org, pid = self._org_with(
            OpenHandsAgentProfile(name='reviewer', llm_profile_ref='Default')
        )
        member = MagicMock(spec=OrgMember)
        member.agent_profiles = None
        member.active_agent_profile_id = pid

        result = store._resolve_active_agent_profile(org, member, {}, None)
        assert result is not None
        dump, resolved_id, revision, _refs, _sandbox, _grouping, _level = result
        assert resolved_id == pid
        assert revision == 0
        assert dump['agent_kind'] == 'openhands'
        # The resolved LLM came from the referenced org LLM profile.
        assert dump['llm']['model'] == 'gpt-4o'

    def test_resolves_profile_with_legacy_mcp_config(self):
        store = self._store()
        org, pid = self._org_with(
            OpenHandsAgentProfile(
                name='reviewer',
                llm_profile_ref='Default',
                mcp_server_refs=['shttp'],
            )
        )
        member = MagicMock(spec=OrgMember)
        member.agent_profiles = None
        member.active_agent_profile_id = pid
        merged_agent_settings = {
            'mcp_config': {
                'mcpServers': {
                    'shttp': {
                        'url': 'https://example.com/mcp',
                        'auth': 'legacy-token',
                    }
                }
            }
        }

        result = store._resolve_active_agent_profile(
            org, member, merged_agent_settings, None
        )

        assert result is not None
        dump, _resolved_id, _revision, _refs, _sandbox, _grouping, _level = result
        assert set(dump['mcp_config']) == {'shttp'}
        assert dump['mcp_config']['shttp']['auth'] == {
            'strategy': 'bearer',
            'value': 'legacy-token',
        }

    def test_resolve_canonicalizes_legacy_litellm_proxy_llm(self):
        """A profile referencing an org LLM profile with a legacy
        ``litellm_proxy/`` managed name must resolve to the canonical
        ``openhands/`` name (proxy base_url dropped), matching the non-profile
        composed path so a profile launch and a plain launch normalize an
        org's pre-canonical llm_profiles identically."""
        from server.constants import LITE_LLM_API_URL

        store = self._store()
        org = MagicMock(spec=Org)
        org.id = ORG_ID
        ap = AgentProfiles()
        save_profile_preserving_identity(
            ap, OpenHandsAgentProfile(name='reviewer', llm_profile_ref='Default')
        )
        pid = next(iter(ap.profiles))
        org.agent_profiles = ap.model_dump(
            mode='json', context={'expose_secrets': True}
        )
        org.llm_profiles = {
            'profiles': {
                'Default': {
                    'model': 'litellm_proxy/claude-opus-5',
                    'base_url': LITE_LLM_API_URL,
                    'api_key': 'orgkey',
                }
            },
            'active': 'Default',
        }
        member = MagicMock(spec=OrgMember)
        member.agent_profiles = None
        member.active_agent_profile_id = pid

        result = store._resolve_active_agent_profile(org, member, {}, None)
        assert result is not None
        dump, _resolved_id, _revision, _refs, _sandbox, _grouping, _level = result
        assert dump['llm']['model'] == 'openhands/claude-opus-5'
        assert dump['llm'].get('base_url') is None

    def test_override_id_wins_over_member_pointer(self):
        store = self._store()
        org, pid = self._org_with(
            OpenHandsAgentProfile(name='reviewer', llm_profile_ref='Default')
        )
        member = MagicMock(spec=OrgMember)
        member.agent_profiles = None
        member.active_agent_profile_id = None  # no ambient pointer at all

        result = store._resolve_active_agent_profile(
            org, member, {}, None, override_agent_profile_id=pid
        )
        assert result is not None
        _dump, resolved_id, _revision, _refs, _sandbox, _grouping, _level = result
        assert resolved_id == pid

    def test_skips_a_grouping_strategy_the_deployment_no_longer_knows(self):
        """A strategy saved under a name this deployment has since dropped
        does not fail the launch: it resolves as unset."""
        store = self._store()
        org, pid = self._org_with(
            OpenHandsAgentProfile(
                name='reviewer',
                llm_profile_ref='Default',
                sandbox_grouping_strategy='RETIRED_STRATEGY',
            )
        )
        member = MagicMock(spec=OrgMember)
        member.agent_profiles = None
        member.active_agent_profile_id = pid

        result = store._resolve_active_agent_profile(org, member, {}, None)

        assert result is not None
        assert result.sandbox_grouping_strategy is None

    def test_resolves_the_profile_sandbox_permission_level(self):
        store = self._store()
        org, pid = self._org_with(
            OpenHandsAgentProfile(
                name='reviewer',
                llm_profile_ref='Default',
                sandbox_permission_level='read_only',
            )
        )
        member = MagicMock(spec=OrgMember)
        member.agent_profiles = None
        member.active_agent_profile_id = pid

        result = store._resolve_active_agent_profile(org, member, {}, None)

        assert result is not None
        assert result.sandbox_permission_level == 'read_only'

    def test_override_id_does_not_mutate_member_pointer(self):
        store = self._store()
        org, pid = self._org_with(
            OpenHandsAgentProfile(name='reviewer', llm_profile_ref='Default')
        )
        member = MagicMock(spec=OrgMember)
        member.agent_profiles = None
        member.active_agent_profile_id = None

        store._resolve_active_agent_profile(
            org, member, {}, None, override_agent_profile_id=pid
        )
        # The override must never be written back to the member's own pointer.
        assert member.active_agent_profile_id is None

    @pytest.mark.asyncio
    async def test_load_override_resolves_without_persisting_pointer(
        self, async_session_maker, patch_agent_routes
    ):
        """Loading with an explicit override_agent_profile_id resolves that
        profile's settings and stamps its id as provenance, but leaves
        org_member.active_agent_profile_id untouched in the database — the
        one-off launch override must never persist as the new default."""
        org_id = patch_agent_routes
        uid = str(USER_ID)

        await save_agent_profile(
            name='reviewer',
            body={'llm_profile_ref': 'Default'},
            effective_org_id=org_id,
            user_id=uid,
        )
        detail = await get_agent_profile(
            name='reviewer', scope='org', effective_org_id=org_id, user_id=uid
        )
        override_id = str(detail.profile.id)
        # The member has NO active pointer at all — the ambient default path
        # would return composed settings, not this profile.
        member_before = await _read_member(async_session_maker, org_id, USER_ID)
        assert member_before.active_agent_profile_id is None

        # Settings.enable_sound_notifications is non-nullable but the User
        # column defaults to NULL; seeded_org doesn't set it since no other
        # test in this file exercises a full load().
        async with async_session_maker() as session:
            user = await session.get(User, USER_ID)
            user.enable_sound_notifications = True
            await session.commit()

        from storage.saas_settings_store import SaasSettingsStore

        with (
            patch('storage.saas_settings_store.a_session_maker', async_session_maker),
            patch('storage.user_store.a_session_maker', async_session_maker),
            patch('storage.org_store.a_session_maker', async_session_maker),
        ):
            store = SaasSettingsStore(uid, effective_org_id=org_id)
            settings = await store.load(override_agent_profile_id=override_id)

        assert settings is not None
        assert settings.active_agent_profile_id == override_id

        member_after = await _read_member(async_session_maker, org_id, USER_ID)
        assert member_after.active_agent_profile_id is None


# ── Persisted vs resolved settings views ────────────────────────────────────


async def _read_org_raw(async_session_maker, org_id):
    async with async_session_maker() as session:
        result = await session.execute(select(Org).where(Org.id == org_id))
        return result.scalars().first()


MEMBER_MCP_SERVERS = {
    'a': {'url': 'https://a.example/mcp'},
    'b': {'url': 'https://b.example/mcp'},
    'c': {'url': 'https://c.example/mcp'},
}


class TestPersistedVsResolvedSettingsView:
    """Plain load() is the persisted view; resolution is a launch-only opt-in
    whose result store() refuses, so a profile's resolved dump (ref-filtered
    mcp_config, the referenced LLM profile's key) can never round-trip into
    the member/org rows."""

    async def _setup_active_profile(
        self,
        async_session_maker,
        org_id,
        mcp_server_refs,
        sandbox_grouping_strategy=None,
        sandbox_permission_level=None,
    ):
        """Profile with the given refs, member pointed at it, member
        mcp_config with three servers, full load() viable."""
        ap = AgentProfiles()
        profile = save_profile_preserving_identity(
            ap,
            OpenHandsAgentProfile(
                name='reviewer',
                llm_profile_ref='Default',
                mcp_server_refs=mcp_server_refs,
                sandbox_grouping_strategy=sandbox_grouping_strategy,
                sandbox_permission_level=sandbox_permission_level,
            ),
        )
        await _set_agent_profiles(async_session_maker, org_id, ap)
        async with async_session_maker() as session:
            user = await session.get(User, USER_ID)
            user.enable_sound_notifications = True
            member = (
                (
                    await session.execute(
                        select(OrgMember).where(
                            OrgMember.org_id == org_id,
                            OrgMember.user_id == USER_ID,
                        )
                    )
                )
                .scalars()
                .first()
            )
            member.active_agent_profile_id = str(profile.id)
            member.agent_settings_diff = {
                'llm': {
                    'model': 'gpt-4o',
                    'base_url': 'https://api.openai.com/v1',
                },
            }
            member.mcp_config = dict(MEMBER_MCP_SERVERS)
            await session.commit()
        return profile

    def _store_patches(self, async_session_maker):
        from contextlib import ExitStack

        stack = ExitStack()
        stack.enter_context(
            patch('storage.saas_settings_store.a_session_maker', async_session_maker)
        )
        stack.enter_context(
            patch('storage.user_store.a_session_maker', async_session_maker)
        )
        stack.enter_context(
            patch('storage.org_store.a_session_maker', async_session_maker)
        )
        return stack

    @pytest.mark.asyncio
    @pytest.mark.parametrize('refs', [['a'], []])
    async def test_plain_load_round_trip_preserves_member_mcp_config(
        self, async_session_maker, patch_agent_routes, refs
    ):
        """F1: a routine load() -> store() round-trip (e.g. a settings PATCH
        touching an unrelated field) while a ref-filtering profile is active
        must not rewrite the member's mcp_config with the filtered view."""
        org_id = patch_agent_routes
        uid = str(USER_ID)
        await self._setup_active_profile(async_session_maker, org_id, refs)

        from storage.saas_settings_store import SaasSettingsStore

        with self._store_patches(async_session_maker):
            store = SaasSettingsStore(uid, effective_org_id=org_id)
            settings = await store.load()

            # The persisted view: no profile resolution happened.
            assert settings is not None
            assert settings.active_agent_profile_id is None
            assert settings.agent_settings.mcp_config is not None
            assert set(settings.agent_settings.mcp_config) == {
                'a',
                'b',
                'c',
            }

            settings.enable_sound_notifications = False  # the unrelated edit
            await store.store(settings)

        member = await _read_member(async_session_maker, org_id, USER_ID)
        stored_mcp = member.mcp_config or {}
        assert set(stored_mcp) == {'a', 'b', 'c'}

    @pytest.mark.asyncio
    @pytest.mark.parametrize('deployment_route', [None, 'proxy', 'direct'])
    async def test_plain_round_trip_keeps_member_llm_key(
        self, async_session_maker, patch_agent_routes, monkeypatch, deployment_route
    ):
        """F2: a routine save while a profile is active must not overwrite the
        member's own LLM key with the referenced LLM profile's key."""
        from storage.encrypt_utils import decrypt_value

        if deployment_route:
            from server import constants

            monkeypatch.setattr(constants, 'DEPLOYMENT_MODE', 'self_hosted')
            monkeypatch.setattr(
                constants, 'OPENHANDS_LLM_PROVIDER_ROUTE', deployment_route
            )
            monkeypatch.setattr(
                constants, 'LITE_LLM_API_URL', 'http://litellm.test:4000'
            )
            monkeypatch.setattr(
                constants, 'OPENHANDS_DEFAULT_LLM_API_KEY', 'deployment-key'
            )

        org_id = patch_agent_routes
        uid = str(USER_ID)
        await self._setup_active_profile(async_session_maker, org_id, ['a'])

        from storage.saas_settings_store import SaasSettingsStore

        with self._store_patches(async_session_maker):
            store = SaasSettingsStore(uid, effective_org_id=org_id)
            settings = await store.load()
            assert settings is not None
            # The persisted view carries the member's effective key, not the
            # 'Default' LLM profile's key ('k').
            assert settings.agent_settings.llm.api_key is not None
            assert (
                settings.agent_settings.llm.api_key.get_secret_value() == 'initial-key'
            )

            settings.enable_sound_notifications = False
            await store.store(settings)

        member = await _read_member(async_session_maker, org_id, USER_ID)
        assert decrypt_value(member._llm_api_key) == 'initial-key'

    @pytest.mark.asyncio
    async def test_agent_settings_edit_persists_while_profile_active(
        self, async_session_maker, patch_agent_routes
    ):
        """F3: with a profile active, agent-settings edits made through the
        settings API must still persist (no silent write-drop).

        The settings API is member-scoped, so the edit lands on the acting
        member's row; the org-wide defaults are only writable through the
        EDIT_ORG_SETTINGS-gated ``POST /orgs/app``.
        """
        org_id = patch_agent_routes
        uid = str(USER_ID)
        await self._setup_active_profile(async_session_maker, org_id, ['a'])

        from storage.saas_settings_store import SaasSettingsStore

        with self._store_patches(async_session_maker):
            store = SaasSettingsStore(uid, effective_org_id=org_id)
            settings = await store.load()
            assert settings is not None
            settings.agent_settings = settings.agent_settings.model_copy(
                update={'tool_concurrency_limit': 4}
            )
            await store.store(settings)

        member = await _read_member(async_session_maker, org_id, USER_ID)
        assert member.agent_settings_diff.get('tool_concurrency_limit') == 4

        org = await _read_org_raw(async_session_maker, org_id)
        assert (org.agent_settings or {}).get('tool_concurrency_limit') != 4

    @pytest.mark.asyncio
    async def test_resolved_load_is_launch_view_and_store_refuses_it(
        self, async_session_maker, patch_agent_routes
    ):
        """resolve_agent_profile=True returns the resolved launch view (the
        profile replaces agent_settings) and store() refuses that object."""
        org_id = patch_agent_routes
        uid = str(USER_ID)
        profile = await self._setup_active_profile(async_session_maker, org_id, ['a'])

        from storage.saas_settings_store import SaasSettingsStore

        with self._store_patches(async_session_maker):
            store = SaasSettingsStore(uid, effective_org_id=org_id)
            settings = await store.load(resolve_agent_profile=True)

            assert settings is not None
            assert settings.active_agent_profile_id == str(profile.id)
            assert settings.active_agent_profile_revision == profile.revision
            # mcp_server_refs=['a'] filtered the member's three servers.
            assert settings.agent_settings.mcp_config is not None
            assert set(settings.agent_settings.mcp_config) == {'a'}
            # The resolved LLM is the referenced 'Default' org LLM profile.
            assert settings.agent_settings.llm.model == 'gpt-4o'

            with pytest.raises(ValueError, match='resolved Agent-Profile'):
                await store.store(settings)

    @pytest.mark.asyncio
    async def test_resolved_load_carries_the_profile_grouping_strategy(
        self, async_session_maker, patch_agent_routes
    ):
        """The launch view carries the active profile's sandbox option, a
        retired sharing strategy as the one sharing option; the persisted view
        never does."""
        org_id = patch_agent_routes
        await self._setup_active_profile(
            async_session_maker,
            org_id,
            [],
            sandbox_grouping_strategy='LEAST_RECENTLY_USED',
        )

        from storage.saas_settings_store import SaasSettingsStore

        with self._store_patches(async_session_maker):
            store = SaasSettingsStore(str(USER_ID), effective_org_id=org_id)
            resolved = await store.load(resolve_agent_profile=True)
            persisted = await store.load()

        assert resolved is not None
        assert persisted is not None
        assert (
            resolved.active_agent_profile_sandbox_grouping_strategy
            == SandboxGroupingStrategy.GROUP_BY_NEWEST
        )
        assert persisted.active_agent_profile_sandbox_grouping_strategy is None

    @pytest.mark.asyncio
    async def test_resolved_load_carries_the_profile_permission_level(
        self, async_session_maker, patch_agent_routes
    ):
        """The launch view carries the active profile's sandbox permission
        level; the persisted view never does."""
        org_id = patch_agent_routes
        await self._setup_active_profile(
            async_session_maker, org_id, [], sandbox_permission_level='read_only'
        )

        from storage.saas_settings_store import SaasSettingsStore

        with self._store_patches(async_session_maker):
            store = SaasSettingsStore(str(USER_ID), effective_org_id=org_id)
            resolved = await store.load(resolve_agent_profile=True)
            persisted = await store.load()

        assert resolved is not None
        assert persisted is not None
        assert resolved.active_agent_profile_sandbox_permission_level == 'read_only'
        assert persisted.active_agent_profile_sandbox_permission_level is None

    @pytest.mark.asyncio
    async def test_default_tools_are_finalized_by_the_runtime(
        self, async_session_maker, patch_agent_routes
    ):
        from openhands.sdk.launch import LaunchRuntime, ResolvedLaunch, finalize
        from storage.saas_settings_store import SaasSettingsStore

        org_id = patch_agent_routes
        await self._setup_active_profile(async_session_maker, org_id, ['a'])
        with self._store_patches(async_session_maker):
            settings = await SaasSettingsStore(
                str(USER_ID), effective_org_id=org_id
            ).load(resolve_agent_profile=True)
        assert settings is not None
        assert settings.agent_settings.tools is None
        source = ResolvedLaunch(settings=settings.agent_settings)
        for available in (False, True):
            agent = finalize(source, LaunchRuntime(browser_available=available)).agent
            assert (
                'browser_tool_set' in {tool.name for tool in agent.tools}
            ) is available

    @pytest.mark.parametrize('error_type', [RuntimeError, TypeError])
    @pytest.mark.asyncio
    async def test_resolver_failure_rejects_launch_but_settings_remain_readable(
        self, async_session_maker, patch_agent_routes, error_type
    ):
        from storage.saas_settings_store import SaasSettingsStore

        org_id = patch_agent_routes
        await self._setup_active_profile(async_session_maker, org_id, ['a'])
        with (
            self._store_patches(async_session_maker),
            patch(
                'storage.saas_settings_store.resolve',
                side_effect=error_type('store unavailable'),
            ),
        ):
            store = SaasSettingsStore(str(USER_ID), effective_org_id=org_id)
            with pytest.raises(HTTPException) as exc:
                await store.load(resolve_agent_profile=True)
            assert exc.value.status_code == 503
            persisted = await store.load()
            assert persisted is not None
            assert set(persisted.agent_settings.mcp_config) == {'a', 'b', 'c'}


# ── Best-effort load must not amplify into data loss ────────────────────────


class TestNoWriteBackWithoutMutation:
    @pytest.mark.asyncio
    async def test_activate_preserves_unparseable_profile(
        self, async_session_maker, patch_agent_routes
    ):
        """F4: /activate is pointer-only — it must not serialize the (best-
        effort loaded) collection back, which would silently erase a stored
        profile that merely failed to parse."""
        org_id = patch_agent_routes
        uid = str(USER_ID)

        await save_agent_profile(
            name='reviewer',
            body={'llm_profile_ref': 'Default'},
            effective_org_id=org_id,
            user_id=uid,
        )
        detail = await get_agent_profile(
            name='reviewer', scope='org', effective_org_id=org_id, user_id=uid
        )
        valid_id = str(detail.profile.id)

        # Simulate schema drift: a stored entry the current model rejects
        # (name violates min_length); it is hidden on load.
        invalid_id = str(uuid.uuid4())
        org = await _read_org_raw(async_session_maker, org_id)
        blob_before = dict(org.agent_profiles)
        blob_before['profiles'] = {
            **blob_before['profiles'],
            invalid_id: {'name': '', 'agent_kind': 'openhands'},
        }
        async with async_session_maker() as session:
            org = (
                (await session.execute(select(Org).where(Org.id == org_id)))
                .scalars()
                .first()
            )
            org.agent_profiles = blob_before
            await session.commit()

        result = await activate_agent_profile(
            profile_id=valid_id, effective_org_id=org_id, user_id=uid
        )
        assert isinstance(result, ActivateAgentProfileResponse)

        member = await _read_member(async_session_maker, org_id, USER_ID)
        assert member.active_agent_profile_id == valid_id
        org = await _read_org_raw(async_session_maker, org_id)
        # The blob is byte-for-byte untouched: the unparseable entry survives.
        assert org.agent_profiles == blob_before
        assert invalid_id in org.agent_profiles['profiles']

    @pytest.mark.asyncio
    async def test_save_keeps_a_newer_schema_profile_and_its_active_pointer(
        self, async_session_maker, patch_agent_routes
    ):
        org_id = patch_agent_routes
        uid = str(USER_ID)
        await save_agent_profile(
            name='reviewer',
            body={'llm_profile_ref': 'Default'},
            effective_org_id=org_id,
            user_id=uid,
        )
        future_id = str(uuid.uuid4())
        future = {
            'id': future_id,
            'name': 'future',
            'agent_kind': 'openhands',
            'schema_version': 99,
        }
        async with async_session_maker() as session:
            org = (
                (await session.execute(select(Org).where(Org.id == org_id)))
                .scalars()
                .first()
            )
            blob = dict(org.agent_profiles)
            blob['profiles'] = {**blob['profiles'], future_id: future}
            blob['active'] = future_id
            org.agent_profiles = blob
            await session.commit()

        await save_agent_profile(
            name='writer',
            body={'llm_profile_ref': 'Default'},
            effective_org_id=org_id,
            user_id=uid,
        )

        org = await _read_org_raw(async_session_maker, org_id)
        assert org.agent_profiles['profiles'][future_id] == future
        assert org.agent_profiles['active'] == future_id
        names = {p['name'] for p in org.agent_profiles['profiles'].values()}
        assert names == {'reviewer', 'writer', 'future'}

    @pytest.mark.asyncio
    async def test_materialize_survives_dry_run_crash(
        self, async_session_maker, patch_agent_routes
    ):
        """F5 (router): a dry-run resolver crash surfaces as an invalid
        diagnostics report, not a 500."""
        org_id = patch_agent_routes
        uid = str(USER_ID)

        await save_agent_profile(
            name='reviewer',
            body={'llm_profile_ref': 'Default'},
            effective_org_id=org_id,
            user_id=uid,
        )

        with patch(
            'server.routes.agent_profiles.preview_launch',
            side_effect=TypeError(
                'resolve_agent_profile_dry_run() missing 1 required '
                "keyword-only argument: 'available_skills'"
            ),
        ):
            diagnostics = await materialize_agent_profile(
                name='reviewer', effective_org_id=org_id, user_id=uid
            )

        assert diagnostics.valid is False
        assert diagnostics.errors == [
            'The profile could not be resolved; repair its configuration or retry.'
        ]


# ── Router permission-boundary integration (real HTTP, real Depends chain) ──
#
# Every other test above calls the route handler *functions* directly, so
# ``require_permission``/``EFFECTIVE_ORG_ID`` never actually run -- the tests
# supply ``user_id``/``effective_org_id`` as plain kwargs. These tests mount
# the real router behind a ``TestClient`` so the actual FastAPI dependency
# chain executes, proving the VIEW/EDIT_ORG_SETTINGS gate for real rather
# than by inspection (mirrors ``test_org_git_claims.py``'s pattern, which
# neither ``org_profiles.py`` nor ``agent_profiles.py`` had before).


@pytest.fixture
def agent_profiles_app():
    """Real app mounting the actual router. ``get_user_id`` is overridden
    (identity only); org resolution stays on the real code path but is
    pinned to ``ORG_ID`` on both sides (``EFFECTIVE_ORG_ID`` and
    ``require_permission``'s own no-path-org_id fallback) so they agree,
    same as a legitimate single-org request would. ``get_user_org_role`` is
    left unpatched here -- each test controls it to select the role under
    test.
    """
    from server.auth.org_context import resolve_effective_org_id

    app = FastAPI()
    app.include_router(agent_profiles_router)
    app.dependency_overrides[get_user_id] = lambda: str(USER_ID)
    app.dependency_overrides[resolve_effective_org_id] = lambda: ORG_ID
    with (
        patch(
            'server.auth.org_context.resolve_target_org_id_for_permission_check',
            AsyncMock(return_value=ORG_ID),
        ),
        patch(
            'server.auth.authorization.get_user_super_role',
            AsyncMock(return_value=None),
        ),
        patch(
            'server.auth.authorization.is_org_suspended',
            AsyncMock(return_value=False),
        ),
    ):
        yield app


def _role(name):
    role = MagicMock()
    role.name = name
    return role


class TestAgentProfilesRouterAuthorizationBoundary:
    def test_member_gets_403_on_save(self, agent_profiles_app):
        with patch(
            'server.auth.authorization.get_user_org_role',
            AsyncMock(return_value=_role('member')),
        ):
            client = TestClient(agent_profiles_app)
            response = client.post(
                '/api/agent-profiles/reviewer', json={'llm_profile_ref': 'Default'}
            )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert 'edit_org_settings' in response.json()['detail'].lower()

    def test_member_gets_403_on_delete(self, agent_profiles_app):
        with patch(
            'server.auth.authorization.get_user_org_role',
            AsyncMock(return_value=_role('member')),
        ):
            client = TestClient(agent_profiles_app)
            response = client.delete('/api/agent-profiles/reviewer')
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert 'edit_org_settings' in response.json()['detail'].lower()

    def test_member_gets_403_on_rename(self, agent_profiles_app):
        with patch(
            'server.auth.authorization.get_user_org_role',
            AsyncMock(return_value=_role('member')),
        ):
            client = TestClient(agent_profiles_app)
            response = client.post(
                '/api/agent-profiles/reviewer/rename', json={'new_name': 'renamed'}
            )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert 'edit_org_settings' in response.json()['detail'].lower()

    def test_non_member_gets_403_on_list(self, agent_profiles_app):
        with patch(
            'server.auth.authorization.get_user_org_role',
            AsyncMock(return_value=None),
        ):
            client = TestClient(agent_profiles_app)
            response = client.get('/api/agent-profiles')
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert 'not a member' in response.json()['detail'].lower()

    def test_non_member_gets_403_on_save(self, agent_profiles_app):
        """A non-admin lacking even VIEW_ORG_SETTINGS must not reach the
        EDIT_ORG_SETTINGS check via some other path either."""
        with patch(
            'server.auth.authorization.get_user_org_role',
            AsyncMock(return_value=None),
        ):
            client = TestClient(agent_profiles_app)
            response = client.post(
                '/api/agent-profiles/reviewer', json={'llm_profile_ref': 'Default'}
            )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert 'not a member' in response.json()['detail'].lower()

    @pytest.mark.asyncio
    async def test_member_can_list_profiles_200(
        self, agent_profiles_app, async_session_maker, patch_agent_routes
    ):
        """A MEMBER has VIEW_ORG_SETTINGS -- the read path must stay open;
        the fix for the write-side gap must not overshoot into blocking
        legitimate reads."""
        org_id = patch_agent_routes
        ap = AgentProfiles()
        save_profile_preserving_identity(
            ap, OpenHandsAgentProfile(name='reviewer', llm_profile_ref='Default')
        )
        await _set_agent_profiles(async_session_maker, org_id, ap)

        with patch(
            'server.auth.authorization.get_user_org_role',
            AsyncMock(return_value=_role('member')),
        ):
            client = TestClient(agent_profiles_app)
            response = client.get('/api/agent-profiles')

        assert response.status_code == status.HTTP_200_OK
        assert [p['name'] for p in response.json()['profiles']] == [
            SEED_PROFILE_NAME,
            'reviewer',
        ]

    @pytest.mark.asyncio
    async def test_admin_can_save_profile_201(
        self, agent_profiles_app, async_session_maker, patch_agent_routes
    ):
        """An ADMIN has EDIT_ORG_SETTINGS -- the write path must stay open."""
        with patch(
            'server.auth.authorization.get_user_org_role',
            AsyncMock(return_value=_role('admin')),
        ):
            client = TestClient(agent_profiles_app)
            response = client.post(
                '/api/agent-profiles/reviewer', json={'llm_profile_ref': 'Default'}
            )

        assert response.status_code == status.HTTP_201_CREATED


class TestProfileSecretScope:
    """``secret_refs`` must reach the launch, and narrow its secrets there.

    The local agent-server filters ``request.secrets`` inside its
    ``agent_profile_id`` branch — a branch cloud never takes, since it resolves
    the profile itself and sends a resolved agent. These cover the cloud-side
    equivalent (OpenHands/enterprise#344).
    """

    def _user(self, refs):
        return UserInfo(active_agent_profile_secret_refs=refs)

    SENT = {
        'DATADOG_API_KEY': 'dd',
        'GITHUB_TOKEN': 'gh',
        'ANTHROPIC_API_KEY': 'ak',
    }

    def test_an_unscoped_profile_leaves_the_secrets_untouched(self):
        assert (
            _apply_profile_secret_scope(dict(self.SENT), self._user(None)) == self.SENT
        )

    def test_a_scoped_profile_keeps_only_the_named_secrets(self):
        got = _apply_profile_secret_scope(
            dict(self.SENT), self._user(['DATADOG_API_KEY'])
        )
        assert got == {'DATADOG_API_KEY': 'dd'}

    def test_an_empty_scope_keeps_nothing(self):
        assert _apply_profile_secret_scope(dict(self.SENT), self._user([])) == {}

    def test_a_git_provider_token_is_not_exempt(self):
        # Strict: GITHUB_TOKEN rides the same channel and is dropped when the
        # profile does not list it. Intended, and the reason the editor shows
        # what a scope excludes.
        got = _apply_profile_secret_scope(
            dict(self.SENT), self._user(['DATADOG_API_KEY'])
        )
        assert 'GITHUB_TOKEN' not in got

    def test_an_acp_provider_credential_is_not_exempt(self):
        got = _apply_profile_secret_scope(
            dict(self.SENT), self._user(['DATADOG_API_KEY'])
        )
        assert 'ANTHROPIC_API_KEY' not in got

    @pytest.mark.parametrize(
        'refs',
        [['DATADOG_API_KEY'], ['OPENHANDS_API_KEY'], []],
        ids=['other_ref', 'own_ref', 'empty_list'],
    )
    @pytest.mark.parametrize('scope', ['personal', 'org'])
    def test_the_openhands_api_key_is_always_kept(self, refs, scope):
        sent = {**self.SENT, 'OPENHANDS_API_KEY': 'oh'}
        user = UserInfo(
            active_agent_profile_scope=scope, active_agent_profile_secret_refs=refs
        )
        got = _apply_profile_secret_scope(dict(sent), user)
        assert got.get('OPENHANDS_API_KEY') == 'oh'
        assert set(got) - {'OPENHANDS_API_KEY'} == set(refs) & set(self.SENT)

    def test_an_org_profile_without_a_list_keeps_everything(self):
        sent = {**self.SENT, 'OPENHANDS_API_KEY': 'oh'}
        user = UserInfo(
            active_agent_profile_scope='org', active_agent_profile_secret_refs=None
        )
        assert _apply_profile_secret_scope(dict(sent), user) == sent

    def test_a_ref_matching_no_supplied_secret_is_a_no_op(self):
        got = _apply_profile_secret_scope(
            dict(self.SENT), self._user(['DATADOG_API_KEY', 'NEVER_SUPPLIED'])
        )
        assert got == {'DATADOG_API_KEY': 'dd'}

    def test_secret_refs_survive_the_settings_to_user_info_projection(self):
        """The seam that would silently disable the scope if it regressed.

        ``AuthUserContext._user_info_from_settings`` rebuilds ``UserInfo`` from
        ``settings.model_dump()``. If that ever became a field-by-field copy,
        the refs would be dropped, the filter would read ``None``, and every
        scoped profile would quietly launch unrestricted.
        """
        settings = Settings(
            active_agent_profile_id='pid',
            active_agent_profile_secret_refs=['DATADOG_API_KEY'],
        )
        user = UserInfo(
            id='u1', **settings.model_dump(context={'expose_secrets': True})
        )
        assert user.active_agent_profile_secret_refs == ['DATADOG_API_KEY']
        assert _apply_profile_secret_scope(
            {'DATADOG_API_KEY': 'dd', 'GITHUB_TOKEN': 'gh'}, user
        ) == {'DATADOG_API_KEY': 'dd'}

    def test_a_deployment_without_agent_profiles_is_unrestricted(self):
        """The file-backed store resolves no profile, so nothing is scoped.

        ``FileSettingsStore.load`` discards the resolve flags outright, so the
        refs stay ``None`` there and the filter must be a pass-through rather
        than an empty allow-list.
        """
        user = UserInfo(id='u1')
        sent = {'GITHUB_TOKEN': 'gh', 'DATADOG_API_KEY': 'dd'}
        assert _apply_profile_secret_scope(dict(sent), user) == sent

    def test_resolution_carries_secret_refs_out_of_the_store(self):
        """Without this the filter above would silently never fire."""
        with patch('storage.database.a_session_maker'):
            from storage.saas_settings_store import SaasSettingsStore
        store = SaasSettingsStore(str(USER_ID))

        org = MagicMock(spec=Org)
        org.id = ORG_ID
        ap = AgentProfiles()
        save_profile_preserving_identity(
            ap,
            OpenHandsAgentProfile(
                name='scoped',
                llm_profile_ref='Default',
                secret_refs=['DATADOG_API_KEY'],
            ),
        )
        org.agent_profiles = ap.model_dump(
            mode='json', context={'expose_secrets': True}
        )
        org.llm_profiles = {
            'profiles': {'Default': {'model': 'gpt-4o', 'api_key': 'orgkey'}},
            'active': 'Default',
        }
        member = MagicMock(spec=OrgMember)
        member.agent_profiles = None
        member.active_agent_profile_id = next(iter(ap.profiles.values())).id

        result = store._resolve_active_agent_profile(org, member, {}, None)
        assert result is not None
        _dump, _id, _revision, refs, _sandbox, _grouping, _level = result
        assert refs == ['DATADOG_API_KEY']


class TestPersonalProfileLaunch:
    _store = TestResolveActiveAgentProfile._store
    _org_with = TestResolveActiveAgentProfile._org_with

    def _personal(self):
        org, pid = self._org_with(
            OpenHandsAgentProfile(
                name='personal-coding',
                llm_profile_ref='Default',
                tools=[],
                secret_refs=['allowed'],
            )
        )
        member = MagicMock(spec=OrgMember)
        member.agent_profiles = org.agent_profiles
        member.active_agent_profile_id = pid
        org.agent_profiles = None
        return org, member, pid

    def test_personal_launch_preserves_selection_and_secret_scope(self):
        org, member, pid = self._personal()
        result = self._store()._resolve_active_agent_profile(org, member, {}, None)
        assert result is not None
        settings, resolved_id, revision, refs, _sandbox, _grouping, _level = result
        assert (resolved_id, revision, refs) == (pid, 0, ['allowed'])
        assert settings['tools'] == []
        assert settings['llm']['model'] == 'gpt-4o'

    def test_another_members_profile_id_cannot_be_selected(self):
        org, member, pid = self._personal()
        member.agent_profiles = None
        member.active_agent_profile_id = None
        with pytest.raises(HTTPException) as exc:
            self._store()._resolve_active_agent_profile(
                org, member, {}, None, override_agent_profile_id=pid
            )
        assert exc.value.status_code == 404

    @pytest.mark.parametrize('broken', ['envelope', 'profile', 'reference'])
    def test_invalid_personal_profile_rejects_instead_of_using_defaults(self, broken):
        org, member, pid = self._personal()
        if broken == 'envelope':
            member.agent_profiles = {'profiles': 'unreadable'}
        elif broken == 'profile':
            member.agent_profiles['profiles'][pid]['schema_version'] = 99
        else:
            member.agent_profiles['profiles'][pid]['llm_profile_ref'] = 'missing'
        with pytest.raises(HTTPException) as exc:
            self._store()._resolve_active_agent_profile(org, member, {}, None)
        assert exc.value.status_code == (503 if broken == 'envelope' else 422)


@pytest.mark.asyncio
async def test_member_can_manage_personal_profiles_without_editing_org(
    agent_profiles_app, async_session_maker, patch_agent_routes
):
    with patch(
        'server.auth.authorization.get_user_org_role',
        AsyncMock(return_value=_role('member')),
    ):
        client = TestClient(agent_profiles_app)
        response = client.post(
            '/api/agent-profiles/personal-coding?scope=personal',
            json={'llm_profile_ref': 'Default', 'tools': []},
        )
        assert response.status_code == 201
        listing = client.get('/api/agent-profiles').json()['profiles']
        assert sorted((p['name'], p['scope']) for p in listing) == [
            (SEED_PROFILE_NAME, 'personal'),
            ('personal-coding', 'personal'),
        ]
        pid = next(p['id'] for p in listing if p['name'] == 'personal-coding')
        assert client.post(f'/api/agent-profiles/{pid}/activate').status_code == 200
        member = await _read_member(async_session_maker, ORG_ID, USER_ID)
        assert member.active_agent_profile_id == pid
        org = await _read_org_raw(async_session_maker, ORG_ID)
        assert org.agent_profiles is None
        assert (
            client.post(
                '/api/agent-profiles/personal-coding/rename?scope=personal',
                json={'new_name': 'renamed'},
            ).status_code
            == 200
        )
        assert (
            client.delete('/api/agent-profiles/renamed?scope=personal').status_code
            == 200
        )
        member = await _read_member(async_session_maker, ORG_ID, USER_ID)
        assert member.active_agent_profile_id is None


@pytest.mark.asyncio
async def test_personal_profiles_are_not_visible_or_activatable_by_another_member(
    agent_profiles_app, async_session_maker, patch_agent_routes
):
    other_id = uuid.uuid4()
    async with async_session_maker() as session:
        session.add(User(id=other_id, current_org_id=ORG_ID))
        session.add(
            OrgMember(
                org_id=ORG_ID,
                user_id=other_id,
                role_id=20,
                llm_api_key='test-key',
                status='active',
            )
        )
        await session.commit()
    await save_agent_profile(
        name='private',
        body={'llm_profile_ref': 'Default'},
        scope='personal',
        effective_org_id=ORG_ID,
        user_id=str(other_id),
    )
    other = await _read_member(async_session_maker, ORG_ID, other_id)
    pid = next(iter(other.agent_profiles['profiles']))
    with patch(
        'server.auth.authorization.get_user_org_role',
        AsyncMock(return_value=_role('member')),
    ):
        client = TestClient(agent_profiles_app)
        listing = client.get('/api/agent-profiles').json()['profiles']
        assert [(p['name'], p['scope']) for p in listing] == [
            (SEED_PROFILE_NAME, 'personal')
        ]
        assert client.get('/api/agent-profiles/private').status_code == 404
        assert client.post(f'/api/agent-profiles/{pid}/activate').status_code == 404


@pytest.mark.asyncio
async def test_deactivate_clears_the_member_default_and_is_idempotent(
    agent_profiles_app, async_session_maker, patch_agent_routes
):
    with patch(
        'server.auth.authorization.get_user_org_role',
        AsyncMock(return_value=_role('member')),
    ):
        client = TestClient(agent_profiles_app)
        assert (
            client.post(
                '/api/agent-profiles/personal-coding?scope=personal',
                json={'llm_profile_ref': 'Default', 'tools': []},
            ).status_code
            == 201
        )
        listing = client.get('/api/agent-profiles').json()['profiles']
        pid = next(p['id'] for p in listing if p['name'] == SEED_PROFILE_NAME)
        assert client.post(f'/api/agent-profiles/{pid}/activate').status_code == 200
        assert (
            client.get('/api/agent-profiles').json()['active_agent_profile_id'] == pid
        )

        response = client.post(f'/api/agent-profiles/{pid}/deactivate')

        assert response.status_code == 200
        assert response.json()['id'] == pid
        member = await _read_member(async_session_maker, ORG_ID, USER_ID)
        assert member.active_agent_profile_id is None
        assert (
            client.get('/api/agent-profiles').json()['active_agent_profile_id'] is None
        )
        # A repeated click after success is a no-op, not an error.
        assert client.post(f'/api/agent-profiles/{pid}/deactivate').status_code == 200


@pytest.mark.asyncio
async def test_deactivate_rejects_a_profile_that_is_not_the_default(
    agent_profiles_app, async_session_maker, patch_agent_routes
):
    with patch(
        'server.auth.authorization.get_user_org_role',
        AsyncMock(return_value=_role('member')),
    ):
        client = TestClient(agent_profiles_app)
        for name in ('first', 'second'):
            assert (
                client.post(
                    f'/api/agent-profiles/{name}?scope=personal',
                    json={'llm_profile_ref': 'Default', 'tools': []},
                ).status_code
                == 201
            )
        ids = {
            p['name']: p['id']
            for p in client.get('/api/agent-profiles').json()['profiles']
        }
        assert (
            client.post(f'/api/agent-profiles/{ids["first"]}/activate').status_code
            == 200
        )

        response = client.post(f'/api/agent-profiles/{ids["second"]}/deactivate')

        assert response.status_code == 409
        member = await _read_member(async_session_maker, ORG_ID, USER_ID)
        assert member.active_agent_profile_id == ids['first']


# ── Organization MCP server listings (OHE-3091) ─────────────────────────────


def _bearer_server(url: str, token: str) -> MCPServer:
    return MCPServer(
        url=url, transport='http', auth={'strategy': 'bearer', 'value': token}
    )


ORG_LISTINGS = {
    'datadog-shared': OrgMcpServer(
        managed_by='org',
        server=_bearer_server('https://dd.example/mcp', 'dd-service-key'),
    ),
    'bifrost': OrgMcpServer(
        managed_by='user',
        server=_bearer_server('https://bifrost.example/mcp', '${BIFROST_TOKEN}'),
    ),
    # Same name as one of the member's own servers (MEMBER_MCP_SERVERS).
    'b': OrgMcpServer(
        managed_by='org', server=MCPServer(url='https://org-b.example/mcp')
    ),
}


async def _set_org_mcp_servers(async_session_maker, org_id, listings):
    async with async_session_maker() as session:
        org = (
            (await session.execute(select(Org).where(Org.id == org_id)))
            .scalars()
            .first()
        )
        org.mcp_servers = dump_org_mcp_servers(listings)
        await session.commit()


async def _set_member_mcp_config(async_session_maker, org_id, servers):
    async with async_session_maker() as session:
        await session.execute(
            update(OrgMember)
            .where(OrgMember.org_id == org_id, OrgMember.user_id == USER_ID)
            .values(mcp_config=dict(servers))
        )
        await session.commit()


def _launch_store_patches(async_session_maker):
    from contextlib import ExitStack

    stack = ExitStack()
    for target in (
        'storage.saas_settings_store.a_session_maker',
        'storage.user_store.a_session_maker',
        'storage.org_store.a_session_maker',
    ):
        stack.enter_context(patch(target, async_session_maker))
    return stack


class TestOrgMcpServerListings:
    """Org listings reach every member's launch view, can be named by personal
    and org Agent Profiles, and never leak into the persisted settings view."""

    @pytest.fixture(autouse=True)
    def _listing_store_db(self, async_session_maker):
        with patch(
            'storage.org_mcp_servers_store.a_session_maker', async_session_maker
        ):
            yield

    @pytest.mark.asyncio
    async def test_org_profile_may_reference_an_org_managed_listing(
        self, async_session_maker, patch_agent_routes
    ):
        org_id = patch_agent_routes
        uid = str(USER_ID)
        await _set_org_mcp_servers(async_session_maker, org_id, ORG_LISTINGS)

        await save_agent_profile(
            name='ops',
            body={'llm_profile_ref': 'Default', 'mcp_server_refs': ['datadog-shared']},
            effective_org_id=org_id,
            user_id=uid,
        )

        detail = await get_agent_profile(
            name='ops', effective_org_id=org_id, user_id=uid
        )
        assert detail.profile.mcp_server_refs == ['datadog-shared']

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'refs, rejected',
        [
            (
                ['bifrost'],
                'bifrost',
            ),  # user-managed: resolves against a personal secret
            (['datadog-shared', 'nope'], 'nope'),  # not a listing at all
        ],
    )
    async def test_org_profile_rejects_other_mcp_references(
        self, async_session_maker, patch_agent_routes, refs, rejected
    ):
        org_id = patch_agent_routes
        await _set_org_mcp_servers(async_session_maker, org_id, ORG_LISTINGS)

        with pytest.raises(HTTPException) as exc:
            await save_agent_profile(
                name='ops',
                body={'llm_profile_ref': 'Default', 'mcp_server_refs': refs},
                effective_org_id=org_id,
                user_id=str(USER_ID),
            )

        assert exc.value.status_code == 422
        assert rejected in exc.value.detail
        assert 'datadog-shared' not in exc.value.detail

    @pytest.mark.asyncio
    @pytest.mark.parametrize('refs', [[], None])
    async def test_org_profile_without_mcp_references_still_saves(
        self, patch_agent_routes, refs
    ):
        org_id = patch_agent_routes
        uid = str(USER_ID)

        await save_agent_profile(
            name='plain',
            body={'llm_profile_ref': 'Default', 'mcp_server_refs': refs},
            effective_org_id=org_id,
            user_id=uid,
        )

        detail = await get_agent_profile(
            name='plain', effective_org_id=org_id, user_id=uid
        )
        assert detail.profile.mcp_server_refs == refs

    @pytest.mark.asyncio
    async def test_launch_view_merges_listings_under_the_members_servers(
        self, async_session_maker, patch_agent_routes
    ):
        org_id = patch_agent_routes
        await _set_org_mcp_servers(async_session_maker, org_id, ORG_LISTINGS)
        await _set_member_mcp_config(async_session_maker, org_id, MEMBER_MCP_SERVERS)

        from storage.saas_settings_store import SaasSettingsStore

        with _launch_store_patches(async_session_maker):
            store = SaasSettingsStore(str(USER_ID), effective_org_id=org_id)
            launch = await store.load(resolve_agent_profile=True)
            plain = await store.load()

        assert launch is not None and plain is not None
        launch_mcp = launch.agent_settings.mcp_config
        assert set(launch_mcp) == {'a', 'b', 'c', 'datadog-shared', 'bifrost'}
        # The member's own server keeps the bare name on a collision.
        assert launch_mcp['b'].url == MEMBER_MCP_SERVERS['b']['url']
        # The org credential rides along for the sandbox, not for the UI.
        assert launch_mcp['datadog-shared'].auth.value.get_secret_value() == (
            'dd-service-key'
        )
        # Conversation-start uses this to skip listings the member has not connected.
        assert launch.org_user_managed_mcp_server_names == ['bifrost']
        with pytest.raises(ValueError, match='resolved Agent-Profile'):
            await store.store(launch)

        # The persisted view a settings round-trip writes back is untouched.
        assert set(plain.agent_settings.mcp_config) == {'a', 'b', 'c'}
        assert plain.org_user_managed_mcp_server_names is None

    @pytest.mark.asyncio
    async def test_launch_view_gives_a_user_managed_oauth_listing_the_members_tokens(
        self, async_session_maker, patch_agent_routes
    ):
        """The member's own tokens reach their launch and stay out of the
        persisted view; a listing they never authorized launches without any."""
        org_id = patch_agent_routes
        oauth_url = 'https://jira.example/mcp'

        def oauth_listing(url: str) -> OrgMcpServer:
            return OrgMcpServer(
                managed_by='user',
                server=MCPServer.model_validate(
                    {
                        'url': url,
                        'transport': 'http',
                        'auth': {
                            'strategy': 'oauth2',
                            'authentication': {'type': 'oauth', 'client_id': 'cid'},
                        },
                    }
                ),
            )

        await _set_org_mcp_servers(
            async_session_maker,
            org_id,
            {
                'jira': oauth_listing(oauth_url),
                'confluence': oauth_listing('https://confluence.example/mcp'),
            },
        )
        async with async_session_maker() as session:
            await session.execute(
                update(OrgMember)
                .where(OrgMember.org_id == org_id, OrgMember.user_id == USER_ID)
                .values(
                    org_mcp_oauth_states={
                        'jira': {
                            'server_url': oauth_url,
                            'client_id': 'cid',
                            'state': {'tokens': {'access_token': 'member-token'}},
                        }
                    }
                )
            )
            await session.commit()

        from storage.saas_settings_store import SaasSettingsStore

        with _launch_store_patches(async_session_maker):
            store = SaasSettingsStore(str(USER_ID), effective_org_id=org_id)
            launch = await store.load(resolve_agent_profile=True)
            plain = await store.load()

        assert launch is not None and plain is not None
        servers = launch.agent_settings.mcp_config
        tokens = servers['jira'].oauth_auth.state.tokens
        assert tokens.access_token.get_secret_value() == 'member-token'
        assert servers['confluence'].oauth_auth.state is None
        assert sorted(launch.org_user_managed_mcp_server_names) == [
            'confluence',
            'jira',
        ]
        assert 'jira' not in plain.agent_settings.mcp_config

    @pytest.mark.asyncio
    async def test_settings_carrying_listing_names_are_refused_by_store(
        self, async_session_maker, patch_agent_routes
    ):
        from storage.saas_settings_store import SaasSettingsStore

        with _launch_store_patches(async_session_maker):
            store = SaasSettingsStore(str(USER_ID), effective_org_id=patch_agent_routes)
            settings = Settings(org_user_managed_mcp_server_names=['bifrost'])
            with pytest.raises(ValueError, match='resolved Agent-Profile'):
                await store.store(settings)

    @pytest.mark.asyncio
    async def test_launch_options_list_personal_and_org_resources(
        self, async_session_maker, patch_agent_routes, monkeypatch
    ):
        org_id = patch_agent_routes
        uid = str(USER_ID)
        await _set_org_mcp_servers(async_session_maker, org_id, ORG_LISTINGS)
        await _set_member_mcp_config(async_session_maker, org_id, MEMBER_MCP_SERVERS)

        async with async_session_maker() as session:
            org = await session.get(Org, org_id)
            profiles = LLMProfiles()
            profiles.save(
                'Team Claude',
                LLM(model='anthropic/claude-sonnet-4', api_key='sk-org'),
            )
            org.llm_profiles = profiles.model_dump(
                mode='json', context={'expose_secrets': True}
            )
            await session.commit()

        # SaaS settings surface the same org profiles plus a materialized default.
        settings = Settings(llm_profiles=profiles)
        settings.llm_profiles.save(
            'Default', LLM(model='openai/gpt-4o-mini', api_key='sk-test-default')
        )

        class PersonalSecrets:
            async def list_personal(self):
                return [('NPM_TOKEN', 'personal npm token')]

        class SharedSecrets:
            async def list_shared(self):
                secret = MagicMock()
                secret.name = 'ORG_OPENAI_KEY'
                secret.description = 'shared OpenAI key'
                return [secret]

        async def personal_store(*_args, **_kwargs):
            return PersonalSecrets()

        async def shared_store(*_args, **_kwargs):
            return SharedSecrets()

        monkeypatch.setattr(
            'server.routes.agent_profiles.SaasSecretsStore.get_instance',
            personal_store,
        )
        monkeypatch.setattr(
            'server.routes.agent_profiles.OrgSecretsStore.get_instance',
            shared_store,
        )

        options = await get_agent_profile_launch_options(
            effective_org_id=org_id, user_id=uid, settings=settings
        )

        assert sorted((p.name, p.scope, p.editable) for p in options.llm_profiles) == [
            ('Default', 'org', False),
            ('Team Claude', 'org', False),
        ]
        assert {(m.scope, m.name, m.editable) for m in options.mcp_servers} >= {
            ('personal', 'a', True),
            ('org', 'datadog-shared', False),
        }
        assert {(s.scope, s.name, s.editable) for s in options.secrets} == {
            ('personal', 'NPM_TOKEN', True),
            ('org', 'ORG_OPENAI_KEY', False),
        }

    async def test_personal_profile_can_choose_an_org_listing(
        self, async_session_maker, patch_agent_routes
    ):
        org_id = patch_agent_routes
        uid = str(USER_ID)
        await _set_org_mcp_servers(async_session_maker, org_id, ORG_LISTINGS)
        await _set_member_mcp_config(async_session_maker, org_id, MEMBER_MCP_SERVERS)
        await save_agent_profile(
            name='mine',
            body={
                'llm_profile_ref': 'Default',
                'mcp_server_refs': ['datadog-shared', 'a'],
            },
            scope='personal',
            effective_org_id=org_id,
            user_id=uid,
        )
        listing = await list_agent_profiles(effective_org_id=org_id, user_id=uid)
        [mine] = [p for p in listing.profiles if p.name == 'mine']
        await activate_agent_profile(
            profile_id=mine.id, effective_org_id=org_id, user_id=uid
        )

        from storage.saas_settings_store import SaasSettingsStore

        with _launch_store_patches(async_session_maker):
            launch = await SaasSettingsStore(uid, effective_org_id=org_id).load(
                resolve_agent_profile=True
            )

        assert launch is not None
        assert set(launch.agent_settings.mcp_config) == {'datadog-shared', 'a'}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        'scope_value, servers, secrets_personal_only',
        [
            (None, {'a', 'b', 'c'}, True),
            (
                'personal_and_organization',
                {'a', 'b', 'c', 'datadog-shared', 'bifrost'},
                False,
            ),
        ],
    )
    async def test_personal_profile_without_lists_takes_org_entries_only_when_it_asks(
        self,
        async_session_maker,
        patch_agent_routes,
        scope_value,
        servers,
        secrets_personal_only,
    ):
        # Arrange
        org_id = patch_agent_routes
        uid = str(USER_ID)
        await _set_org_mcp_servers(async_session_maker, org_id, ORG_LISTINGS)
        await _set_member_mcp_config(async_session_maker, org_id, MEMBER_MCP_SERVERS)
        await _save_and_activate(
            'mine',
            {
                'llm_profile_ref': 'Default',
                'mcp_server_scope': scope_value,
                'secret_scope': scope_value,
            },
            scope='personal',
        )

        from storage.saas_settings_store import SaasSettingsStore

        # Act
        with _launch_store_patches(async_session_maker):
            launch = await SaasSettingsStore(uid, effective_org_id=org_id).load(
                resolve_agent_profile=True
            )

        # Assert
        assert launch is not None
        assert set(launch.agent_settings.mcp_config) == servers
        assert (
            launch.active_agent_profile_personal_secrets_only is secrets_personal_only
        )

    @pytest.mark.asyncio
    async def test_materialize_resolves_an_org_listing_reference(
        self, async_session_maker, patch_agent_routes
    ):
        org_id = patch_agent_routes
        uid = str(USER_ID)
        await _set_org_mcp_servers(async_session_maker, org_id, ORG_LISTINGS)
        await save_agent_profile(
            name='ops',
            body={'llm_profile_ref': 'Default', 'mcp_server_refs': ['datadog-shared']},
            effective_org_id=org_id,
            user_id=uid,
        )

        diag = await materialize_agent_profile(
            name='ops', effective_org_id=org_id, user_id=uid
        )

        assert diag.valid is True, diag.errors

    @pytest.mark.asyncio
    async def test_materialize_previews_a_personal_profile_on_the_members_own_servers(
        self, async_session_maker, patch_agent_routes
    ):
        # Arrange
        org_id = patch_agent_routes
        uid = str(USER_ID)
        await _set_org_mcp_servers(async_session_maker, org_id, ORG_LISTINGS)
        await _set_member_mcp_config(async_session_maker, org_id, MEMBER_MCP_SERVERS)
        await save_agent_profile(
            name='mine',
            body={'llm_profile_ref': 'Default'},
            scope='personal',
            effective_org_id=org_id,
            user_id=uid,
        )

        # Act
        diag = await materialize_agent_profile(
            name='mine', scope='personal', effective_org_id=org_id, user_id=uid
        )

        # Assert
        assert diag.valid is True, diag.errors
        assert set(diag.resolved_mcp_config_keys) == {'a', 'b', 'c'}


# ── Active-profile kind sync (OHE-3851) ─────────────────────────────────────

# What ACP onboarding (``POST /api/v1/settings``) leaves in the member diff.
_ACP_MEMBER_DIFF = {
    'schema_version': 9,
    'agent_kind': 'acp',
    'acp_server': 'claude-code',
}


async def _set_member_agent_settings_diff(async_session_maker, diff):
    async with async_session_maker() as session:
        member = await session.get(OrgMember, (ORG_ID, USER_ID))
        member.agent_settings_diff = diff
        await session.commit()


@contextmanager
def _member_saas_store(async_session_maker):
    """``SaasSettingsStore`` for USER_ID, bound to the test database."""
    from storage.saas_settings_store import SaasSettingsStore

    with _launch_store_patches(async_session_maker):
        yield SaasSettingsStore(str(USER_ID), effective_org_id=ORG_ID)


async def _save_and_activate(name, body, scope='org'):
    uid = str(USER_ID)
    await save_agent_profile(
        name=name, body=body, scope=scope, effective_org_id=ORG_ID, user_id=uid
    )
    listing = await list_agent_profiles(effective_org_id=ORG_ID, user_id=uid)
    profile_id = next(p.id for p in listing.profiles if p.name == name)
    await activate_agent_profile(
        profile_id=profile_id, effective_org_id=ORG_ID, user_id=uid
    )
    return profile_id


@pytest.mark.asyncio
async def test_activating_an_openhands_profile_replaces_the_stale_acp_kind(
    async_session_maker, patch_agent_routes
):
    """After ACP onboarding, switching to an OpenHands profile must make the
    persisted settings view (``GET /api/settings``) report OpenHands too."""
    await _set_member_agent_settings_diff(async_session_maker, _ACP_MEMBER_DIFF)

    await _save_and_activate('reviewer', {'llm_profile_ref': 'Default'})

    with _member_saas_store(async_session_maker) as store:
        settings = await store.load()
    assert settings is not None
    assert settings.agent_settings.agent_kind == 'openhands'


@pytest.mark.asyncio
@pytest.mark.parametrize('effort', ['high', None])
async def test_activating_an_acp_profile_switches_the_settings_kind_to_acp(
    async_session_maker, patch_agent_routes, effort
):
    await _save_and_activate(
        'claude',
        {'agent_kind': 'acp', 'acp_server': 'claude-code', 'acp_effort': effort},
        scope='personal',
    )

    with _member_saas_store(async_session_maker) as store:
        settings = await store.load(resolve_agent_profile=True)
    assert settings is not None
    assert settings.agent_settings.agent_kind == 'acp'
    assert settings.agent_settings.acp_effort == effort


@pytest.mark.asyncio
async def test_managed_key_heal_sees_the_openhands_kind_after_switching_back(
    async_session_maker, patch_agent_routes
):
    """``_maybe_refresh_managed_llm_key`` verifies and rotates only when
    ``get_current_managed_llm_key`` returns the member's key; a member diff
    still saying ACP made it return None for an OpenHands profile launch."""
    from server.constants import LITE_LLM_API_URL

    await _set_member_agent_settings_diff(async_session_maker, _ACP_MEMBER_DIFF)
    # The org's default LLM routes through the managed proxy.
    async with async_session_maker() as session:
        org = await session.get(Org, ORG_ID)
        org.llm_profiles = {
            'profiles': {
                'Default': {
                    'model': 'anthropic/claude-sonnet-4-5-20250929',
                    'base_url': LITE_LLM_API_URL,
                }
            },
            'active': 'Default',
        }
        await session.commit()

    await _save_and_activate('reviewer', {'llm_profile_ref': 'Default'})

    with _member_saas_store(async_session_maker) as store:
        assert await store.get_current_managed_llm_key() == 'initial-key'


@pytest.mark.asyncio
async def test_saving_the_active_personal_profile_with_a_new_kind_updates_settings(
    async_session_maker, patch_agent_routes
):
    """An overwrite keeps the profile id, so the active pointer stays put and
    the persisted kind must follow the edit instead."""
    uid = str(USER_ID)
    await _set_member_agent_settings_diff(async_session_maker, _ACP_MEMBER_DIFF)
    profile_id = await _save_and_activate(
        'mine', {'agent_kind': 'acp', 'acp_server': 'claude-code'}, scope='personal'
    )

    await save_agent_profile(
        name='mine',
        body={'llm_profile_ref': 'Default'},
        scope='personal',
        effective_org_id=ORG_ID,
        user_id=uid,
    )

    member = await _read_member(async_session_maker, ORG_ID, USER_ID)
    assert member.active_agent_profile_id == profile_id
    with _member_saas_store(async_session_maker) as store:
        settings = await store.load()
    assert settings is not None
    assert settings.agent_settings.agent_kind == 'openhands'


@pytest.mark.asyncio
async def test_launch_without_a_profile_runs_the_last_activated_kind(
    async_session_maker, patch_agent_routes
):
    """Deleting the active profile clears the pointer, so the launch view falls
    back to the composed settings; those must not have kept the ACP kind from
    before the switch."""
    await _set_member_agent_settings_diff(async_session_maker, _ACP_MEMBER_DIFF)
    await _save_and_activate('reviewer', {'llm_profile_ref': 'Default'})

    await delete_agent_profile(
        name='reviewer', effective_org_id=ORG_ID, user_id=str(USER_ID)
    )

    with _member_saas_store(async_session_maker) as store:
        settings = await store.load(resolve_agent_profile=True)
    assert settings is not None
    assert settings.active_agent_profile_id is None
    assert settings.agent_settings.agent_kind == 'openhands'


# ── Agent Profile sandbox image + organization default (OHE-4186) ──────────

_IMAGE = 'registry.example/agent-server:data-science'
_SPECS = PresetSandboxSpecService(
    specs=[
        SandboxSpecInfo(id='registry.example/agent-server:default', command=None),
        SandboxSpecInfo(id=_IMAGE, command=None),
    ]
)


def _profile_body(
    image: str | None = None,
    grouping_strategy: str | None = None,
    permission_level: str | None = None,
) -> dict:
    body: dict = {'llm_profile_ref': 'Default'}
    if image is not None:
        body['sandbox'] = {'spec_id': image}
    if grouping_strategy is not None:
        body['sandbox_grouping_strategy'] = grouping_strategy
    if permission_level is not None:
        body['sandbox_permission_level'] = permission_level
    return body


async def _save(
    name, scope='org', image=None, grouping_strategy=None, permission_level=None
):
    await save_agent_profile(
        name=name,
        body=_profile_body(image, grouping_strategy, permission_level),
        scope=scope,
        effective_org_id=ORG_ID,
        user_id=str(USER_ID),
        sandbox_spec_service=_SPECS,
    )
    listing = await list_agent_profiles(effective_org_id=ORG_ID, user_id=str(USER_ID))
    return next(p.id for p in listing.profiles if p.name == name and p.scope == scope)


class TestProfileSandboxImage:
    @pytest.mark.asyncio
    @pytest.mark.parametrize('scope', ['org', 'personal'])
    async def test_save_keeps_an_advertised_image(self, patch_agent_routes, scope):
        await _save('data-science', scope=scope, image=_IMAGE)

        detail = await get_agent_profile(
            name='data-science',
            scope=scope,
            effective_org_id=ORG_ID,
            user_id=str(USER_ID),
        )

        assert detail.profile.sandbox is not None
        assert detail.profile.sandbox.spec_id == _IMAGE

    @pytest.mark.asyncio
    @pytest.mark.parametrize('scope', ['org', 'personal'])
    async def test_save_rejects_an_image_the_deployment_does_not_offer(
        self, patch_agent_routes, scope
    ):
        with pytest.raises(HTTPException) as exc:
            await _save('data-science', scope=scope, image='registry.example/x:1')

        assert exc.value.status_code == 422
        listing = await list_agent_profiles(
            effective_org_id=ORG_ID, user_id=str(USER_ID)
        )
        assert 'data-science' not in [p.name for p in listing.profiles]

    @pytest.mark.asyncio
    async def test_clearing_the_image_saves_a_profile_without_one(
        self, patch_agent_routes
    ):
        await _save('data-science', image=_IMAGE)
        await _save('data-science')

        detail = await get_agent_profile(
            name='data-science', effective_org_id=ORG_ID, user_id=str(USER_ID)
        )
        assert detail.profile.sandbox is None


class TestProfileSandboxGroupingStrategy:
    @pytest.mark.asyncio
    @pytest.mark.parametrize('scope', ['org', 'personal'])
    async def test_save_keeps_a_grouping_strategy_without_a_sandbox_spec(
        self, patch_agent_routes, scope
    ):
        await _save('reviewer', scope=scope, grouping_strategy='GROUP_BY_NEWEST')

        detail = await get_agent_profile(
            name='reviewer',
            scope=scope,
            effective_org_id=ORG_ID,
            user_id=str(USER_ID),
        )

        assert detail.profile.sandbox_grouping_strategy == 'GROUP_BY_NEWEST'
        assert detail.profile.sandbox is None

    @pytest.mark.asyncio
    async def test_save_stores_a_retired_sharing_strategy_as_the_sharing_option(
        self, patch_agent_routes
    ):
        # Arrange / Act: a client that edits an older profile sends its stored
        # strategy back.
        await _save('reviewer', grouping_strategy='FEWEST_CONVERSATIONS')

        # Assert
        detail = await get_agent_profile(
            name='reviewer', effective_org_id=ORG_ID, user_id=str(USER_ID)
        )
        assert detail.profile.sandbox_grouping_strategy == 'GROUP_BY_NEWEST'

    @pytest.mark.asyncio
    async def test_save_rejects_a_grouping_strategy_the_deployment_does_not_know(
        self, patch_agent_routes
    ):
        with pytest.raises(HTTPException) as exc:
            await _save('reviewer', grouping_strategy='SHARE_EVERYTHING')

        assert exc.value.status_code == 422
        listing = await list_agent_profiles(
            effective_org_id=ORG_ID, user_id=str(USER_ID)
        )
        assert 'reviewer' not in [p.name for p in listing.profiles]

    @pytest.mark.asyncio
    @pytest.mark.parametrize('scope', ['org', 'personal'])
    @pytest.mark.parametrize('level', ['read_only', 'agent_runner', 'full_access'])
    async def test_save_keeps_a_permission_level_without_a_sandbox_spec(
        self, patch_agent_routes, scope, level
    ):
        await _save('reviewer', scope=scope, permission_level=level)

        detail = await get_agent_profile(
            name='reviewer', effective_org_id=ORG_ID, user_id=str(USER_ID)
        )
        assert detail.profile.sandbox_permission_level == level
        assert detail.profile.sandbox is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize('level', ['root', 'READ_ONLY'])
    async def test_save_rejects_a_permission_level_the_deployment_does_not_know(
        self, patch_agent_routes, level
    ):
        with pytest.raises(HTTPException) as exc:
            await _save('reviewer', permission_level=level)

        assert exc.value.status_code == 422
        listing = await list_agent_profiles(
            effective_org_id=ORG_ID, user_id=str(USER_ID)
        )
        assert 'reviewer' not in [p.name for p in listing.profiles]


class TestProfileResourceScopes:
    @pytest.mark.asyncio
    @pytest.mark.parametrize('field', ['secret_scope', 'mcp_server_scope'])
    async def test_save_rejects_a_scope_the_deployment_does_not_know(
        self, patch_agent_routes, field
    ):
        # Act
        with pytest.raises(HTTPException) as exc:
            await save_agent_profile(
                name='mine',
                body={'llm_profile_ref': 'Default', field: 'organization'},
                scope='personal',
                effective_org_id=ORG_ID,
                user_id=str(USER_ID),
            )

        # Assert
        assert exc.value.status_code == 422
        listing = await list_agent_profiles(
            effective_org_id=ORG_ID, user_id=str(USER_ID)
        )
        assert 'mine' not in [p.name for p in listing.profiles]


class TestOrgDefaultAgentProfile:
    @pytest.mark.asyncio
    async def test_legacy_acp_profile_cannot_be_the_org_default(
        self, agent_profiles_app, async_session_maker, patch_agent_routes
    ):
        profiles = AgentProfiles()
        legacy = save_profile_preserving_identity(
            profiles, ACPAgentProfile(name='legacy', acp_server='claude-code')
        )
        async with async_session_maker() as session:
            await session.execute(
                update(Org)
                .where(Org.id == ORG_ID)
                .values(agent_profiles=profiles.model_dump(mode='json'))
            )
            await session.commit()

        with patch(
            'server.auth.authorization.get_user_org_role',
            AsyncMock(return_value=_role('owner')),
        ):
            response = TestClient(agent_profiles_app).post(
                f'/api/agent-profiles/{legacy.id}/org-default'
            )

        assert response.status_code == 422
        listing = await list_agent_profiles(
            effective_org_id=ORG_ID, user_id=str(USER_ID)
        )
        assert listing.org_default_agent_profile_id is None

    @pytest.mark.asyncio
    async def test_set_and_clear_the_org_default(self, patch_agent_routes):
        pid = await _save('team', image=_IMAGE)

        await set_org_default_agent_profile(
            profile_id=pid, effective_org_id=ORG_ID, user_id=str(USER_ID)
        )
        listing = await list_agent_profiles(
            effective_org_id=ORG_ID, user_id=str(USER_ID)
        )
        assert listing.org_default_agent_profile_id == pid
        # No selection of their own: the member launches with the default.
        assert listing.active_agent_profile_id == pid

        await clear_org_default_agent_profile(
            profile_id=pid, effective_org_id=ORG_ID, user_id=str(USER_ID)
        )
        await clear_org_default_agent_profile(
            profile_id=pid, effective_org_id=ORG_ID, user_id=str(USER_ID)
        )
        listing = await list_agent_profiles(
            effective_org_id=ORG_ID, user_id=str(USER_ID)
        )
        assert listing.org_default_agent_profile_id is None
        assert listing.active_agent_profile_id is None

    @pytest.mark.asyncio
    async def test_a_personal_profile_cannot_be_the_org_default(
        self, patch_agent_routes
    ):
        pid = await _save('mine', scope='personal')

        with pytest.raises(HTTPException) as exc:
            await set_org_default_agent_profile(
                profile_id=pid, effective_org_id=ORG_ID, user_id=str(USER_ID)
            )

        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_clear_rejects_a_stale_page(self, patch_agent_routes):
        current = await _save('current')
        other = await _save('other')
        await set_org_default_agent_profile(
            profile_id=current, effective_org_id=ORG_ID, user_id=str(USER_ID)
        )

        with pytest.raises(HTTPException) as exc:
            await clear_org_default_agent_profile(
                profile_id=other, effective_org_id=ORG_ID, user_id=str(USER_ID)
            )

        assert exc.value.status_code == 409
        listing = await list_agent_profiles(
            effective_org_id=ORG_ID, user_id=str(USER_ID)
        )
        assert listing.org_default_agent_profile_id == current

    @pytest.mark.asyncio
    async def test_member_selection_wins_over_the_org_default(self, patch_agent_routes):
        default = await _save('team', image=_IMAGE)
        mine = await _save('mine', scope='personal')
        await set_org_default_agent_profile(
            profile_id=default, effective_org_id=ORG_ID, user_id=str(USER_ID)
        )
        await activate_agent_profile(
            profile_id=mine, effective_org_id=ORG_ID, user_id=str(USER_ID)
        )

        listing = await list_agent_profiles(
            effective_org_id=ORG_ID, user_id=str(USER_ID)
        )

        assert listing.active_agent_profile_id == mine
        assert listing.org_default_agent_profile_id == default

    @pytest.mark.asyncio
    async def test_rename_keeps_and_delete_clears_the_org_default(
        self, async_session_maker, patch_agent_routes
    ):
        pid = await _save('team')
        await set_org_default_agent_profile(
            profile_id=pid, effective_org_id=ORG_ID, user_id=str(USER_ID)
        )

        await rename_agent_profile(
            name='team',
            request=RenameAgentProfileRequest(new_name='platform'),
            effective_org_id=ORG_ID,
            user_id=str(USER_ID),
        )
        listing = await list_agent_profiles(
            effective_org_id=ORG_ID, user_id=str(USER_ID)
        )
        assert listing.org_default_agent_profile_id == pid

        await delete_agent_profile(
            name='platform', effective_org_id=ORG_ID, user_id=str(USER_ID)
        )
        async with async_session_maker() as session:
            org = await session.get(Org, ORG_ID)
        assert org.agent_profiles['active'] is None


class TestOrgDefaultAuthorization:
    @pytest.mark.parametrize('method', ['post', 'delete'])
    def test_member_gets_403(self, agent_profiles_app, method):
        with patch(
            'server.auth.authorization.get_user_org_role',
            AsyncMock(return_value=_role('member')),
        ):
            client = TestClient(agent_profiles_app)
            response = client.request(
                method, f'/api/agent-profiles/{uuid.uuid4()}/org-default'
            )
        assert response.status_code == status.HTTP_403_FORBIDDEN


class TestLaunchProfileImage:
    """``_resolve_active_agent_profile`` carries the chosen profile's image."""

    _store = TestResolveActiveAgentProfile._store

    def _org(self, *profiles, default_index=None):
        org = MagicMock(spec=Org)
        org.id = ORG_ID
        ap = AgentProfiles()
        ids = [str(save_profile_preserving_identity(ap, p).id) for p in profiles]
        if default_index is not None:
            ap.active = ids[default_index]
        org.agent_profiles = ap.model_dump(
            mode='json', context={'expose_secrets': True}
        )
        org.llm_profiles = {
            'profiles': {'Default': {'model': 'gpt-4o', 'api_key': 'orgkey'}},
            'active': 'Default',
        }
        return org, ids

    @staticmethod
    def _member(pointer=None):
        member = MagicMock(spec=OrgMember)
        member.agent_profiles = None
        member.active_agent_profile_id = pointer
        return member

    @staticmethod
    def _profile(name, image=None):
        return OpenHandsAgentProfile.model_validate(
            {'name': name, **_profile_body(image)}
        )

    def test_org_default_profile_supplies_its_image(self):
        org, [pid] = self._org(self._profile('team', _IMAGE), default_index=0)

        resolved = self._store()._resolve_active_agent_profile(
            org, self._member(), {}, None
        )

        assert (resolved.profile_id, resolved.sandbox_spec_id) == (pid, _IMAGE)

    def test_a_selected_profile_without_an_image_does_not_inherit_the_default(
        self,
    ):
        org, [_default, plain] = self._org(
            self._profile('team', _IMAGE), self._profile('plain'), default_index=0
        )

        resolved = self._store()._resolve_active_agent_profile(
            org, self._member(plain), {}, None
        )

        assert resolved.profile_id == plain
        assert resolved.sandbox_spec_id is None

    def test_an_explicit_profile_supplies_its_own_image(self):
        org, [_default, chosen] = self._org(
            self._profile('team'), self._profile('ds', _IMAGE), default_index=0
        )

        resolved = self._store()._resolve_active_agent_profile(
            org, self._member(), {}, None, override_agent_profile_id=chosen
        )

        assert (resolved.profile_id, resolved.sandbox_spec_id) == (chosen, _IMAGE)

    def test_a_legacy_envelope_without_sandbox_loads(self):
        org, [pid] = self._org(self._profile('team'), default_index=0)
        for raw in org.agent_profiles['profiles'].values():
            raw.pop('sandbox', None)

        resolved = self._store()._resolve_active_agent_profile(
            org, self._member(), {}, None
        )

        assert (resolved.profile_id, resolved.sandbox_spec_id) == (pid, None)
